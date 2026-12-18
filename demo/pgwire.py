"""Minimal PostgreSQL client using only the Python standard library.

Why this exists: the demo must run on any teammate's machine without `pip install`.
It speaks the PostgreSQL wire protocol (v3, "simple query") and supports the
authentication methods PostgreSQL uses in practice: trust, password, md5 and
SCRAM-SHA-256 (the default since PostgreSQL 14).

It is deliberately small: text-format results, client-side parameter quoting,
no SSL, no COPY. Use it as:

    conn = connect(host, port, user, password, database)
    conn.begin("REPEATABLE READ")
    row = conn.query("SELECT * FROM seats WHERE seat_id = %s FOR UPDATE", [12]).one()
    conn.commit()
"""
import base64
import hashlib
import hmac
import os
import re
import socket
import struct
import unicodedata


class PgError(Exception):
    """An ErrorResponse from the server. `sqlstate` is the five-character SQLSTATE code."""

    def __init__(self, fields):
        self.fields = fields
        self.sqlstate = fields.get("C", "")
        self.message = fields.get("M", "")
        super().__init__("%s (SQLSTATE %s)" % (self.message, self.sqlstate))


class Result:
    def __init__(self, rows, rowcount, tag):
        self.rows = rows
        self.rowcount = rowcount
        self.tag = tag

    def one(self):
        return self.rows[0] if self.rows else None

    def scalar(self):
        row = self.one()
        return next(iter(row.values())) if row else None


_INT_OIDS = {20, 21, 23, 26}
_FLOAT_OIDS = {700, 701, 1700}


def _convert(oid, raw):
    if raw is None:
        return None
    text = raw.decode("utf-8")
    if oid in _INT_OIDS:
        return int(text)
    if oid in _FLOAT_OIDS:
        return float(text)
    if oid == 16:
        return text == "t"
    return text


def _literal(value):
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, int):
        return str(int(value))
    if isinstance(value, float):
        return repr(float(value))
    if isinstance(value, str):
        if "\x00" in value:
            raise ValueError("NUL character in string parameter")
        return "'" + value.replace("'", "''") + "'"
    raise TypeError("unsupported parameter type: %s" % type(value).__name__)


def bind(sql, params):
    """Replace each %s with a safely quoted literal. A literal percent sign is written %%."""
    parts = re.split(r"(%s|%%)", sql)
    out, used = [], 0
    for part in parts:
        if part == "%s":
            if used >= len(params):
                raise ValueError("not enough parameters for query")
            out.append(_literal(params[used]))
            used += 1
        elif part == "%%":
            out.append("%")
        else:
            out.append(part)
    if used != len(params):
        raise ValueError("too many parameters for query")
    return "".join(out)


def _parse_fields(payload):
    fields, i = {}, 0
    while i < len(payload) and payload[i:i + 1] != b"\x00":
        code = payload[i:i + 1].decode("ascii")
        end = payload.index(b"\x00", i + 1)
        fields[code] = payload[i + 1:end].decode("utf-8", "replace")
        i = end + 1
    return fields


class Connection:
    def __init__(self, host, port, user, password, database, timeout=60):
        self.sock = socket.create_connection((host, int(port)), timeout=timeout)
        self.sock.settimeout(timeout)
        self.server_params = {}
        self.tx_status = "I"
        try:
            self._startup(user, password or "", database)
        except BaseException:
            self.sock.close()
            raise

    # ----------------------------------------------------------- low level
    def _send(self, kind, payload):
        if kind is None:   # startup message has no type byte
            self.sock.sendall(struct.pack("!I", len(payload) + 4) + payload)
        else:
            self.sock.sendall(kind + struct.pack("!I", len(payload) + 4) + payload)

    def _recv_exact(self, n):
        chunks = []
        while n:
            chunk = self.sock.recv(n)
            if not chunk:
                raise ConnectionError("server closed the connection")
            chunks.append(chunk)
            n -= len(chunk)
        return b"".join(chunks)

    def _read(self):
        kind = self._recv_exact(1)
        length = struct.unpack("!I", self._recv_exact(4))[0]
        return kind, self._recv_exact(length - 4)

    # ------------------------------------------------------------- startup
    def _startup(self, user, password, database):
        payload = struct.pack("!I", 196608)  # protocol 3.0
        for key, value in (("user", user), ("database", database),
                           ("client_encoding", "UTF8"), ("application_name", "cinema-demo")):
            payload += key.encode() + b"\x00" + value.encode() + b"\x00"
        self._send(None, payload + b"\x00")

        scram = {}
        while True:
            kind, p = self._read()
            if kind == b"R":
                code = struct.unpack("!I", p[:4])[0]
                if code == 0:
                    continue
                if code == 3:                                   # cleartext password
                    self._send(b"p", password.encode() + b"\x00")
                elif code == 5:                                 # md5
                    inner = hashlib.md5(password.encode() + user.encode()).hexdigest()
                    outer = hashlib.md5(inner.encode() + p[4:8]).hexdigest()
                    self._send(b"p", b"md5" + outer.encode() + b"\x00")
                elif code == 10:                                # SASL: start SCRAM
                    if b"SCRAM-SHA-256" not in p[4:].split(b"\x00"):
                        raise PgError({"C": "28000", "M": "server offers no supported SASL mechanism"})
                    scram["nonce"] = base64.b64encode(os.urandom(18)).decode()
                    scram["first_bare"] = "n=,r=" + scram["nonce"]
                    data = ("n,," + scram["first_bare"]).encode()
                    self._send(b"p", b"SCRAM-SHA-256\x00" + struct.pack("!i", len(data)) + data)
                elif code == 11:                                # SASL continue
                    self._scram_continue(p[4:].decode(), password, scram)
                    self._send(b"p", scram["final"])
                elif code == 12:                                # SASL final: verify server
                    got = p[4:].decode()
                    if got != "v=" + scram["server_sig"]:
                        raise PgError({"C": "28000", "M": "SCRAM server signature mismatch"})
                else:
                    raise PgError({"C": "28000", "M": "unsupported authentication method (code %d)" % code})
            elif kind == b"E":
                raise PgError(_parse_fields(p))
            elif kind == b"S":
                k, v = p.rstrip(b"\x00").split(b"\x00", 1)
                self.server_params[k.decode()] = v.decode()
            elif kind == b"Z":
                self.tx_status = p[:1].decode()
                return
            # 'K' (backend key) and 'N' (notice) are ignored

    @staticmethod
    def _scram_continue(server_first, password, scram):
        attrs = dict(item.split("=", 1) for item in server_first.split(","))
        nonce, salt, iterations = attrs["r"], base64.b64decode(attrs["s"]), int(attrs["i"])
        if not nonce.startswith(scram["nonce"]):
            raise PgError({"C": "28000", "M": "SCRAM nonce mismatch"})
        salted = hashlib.pbkdf2_hmac("sha256", unicodedata.normalize("NFKC", password).encode(), salt, iterations)
        client_key = hmac.new(salted, b"Client Key", hashlib.sha256).digest()
        stored_key = hashlib.sha256(client_key).digest()
        without_proof = "c=biws,r=" + nonce
        auth_message = ",".join([scram["first_bare"], server_first, without_proof]).encode()
        signature = hmac.new(stored_key, auth_message, hashlib.sha256).digest()
        proof = bytes(a ^ b for a, b in zip(client_key, signature))
        server_key = hmac.new(salted, b"Server Key", hashlib.sha256).digest()
        scram["server_sig"] = base64.b64encode(hmac.new(server_key, auth_message, hashlib.sha256).digest()).decode()
        scram["final"] = (without_proof + ",p=" + base64.b64encode(proof).decode()).encode()

    # -------------------------------------------------------------- public
    def query(self, sql, params=None):
        """Run one SQL command (or a script) and return the Result of the last command."""
        if params is not None:
            sql = bind(sql, params)
        self._send(b"Q", sql.encode("utf-8") + b"\x00")
        return self._collect()

    def _collect(self):
        columns, rows, last, error = [], [], Result([], 0, ""), None
        while True:
            kind, p = self._read()
            if kind == b"T":
                n = struct.unpack("!H", p[:2])[0]
                i, columns = 2, []
                for _ in range(n):
                    end = p.index(b"\x00", i)
                    name = p[i:end].decode()
                    oid = struct.unpack("!I", p[end + 7:end + 11])[0]
                    columns.append((name, oid))
                    i = end + 19
                rows = []
            elif kind == b"D":
                n = struct.unpack("!H", p[:2])[0]
                i, row = 2, {}
                for idx in range(n):
                    size = struct.unpack("!i", p[i:i + 4])[0]
                    i += 4
                    raw = None
                    if size >= 0:
                        raw, i = p[i:i + size], i + size
                    row[columns[idx][0]] = _convert(columns[idx][1], raw)
                rows.append(row)
            elif kind == b"C":
                tag = p.rstrip(b"\x00").decode()
                last_word = tag.split()[-1] if tag else ""
                last = Result(rows, int(last_word) if last_word.isdigit() else 0, tag)
                columns, rows = [], []
            elif kind == b"E":
                error = PgError(_parse_fields(p))
            elif kind == b"Z":
                self.tx_status = p[:1].decode()
                if error:
                    raise error
                return last
            # 'N' notice, 'S' parameter status, 'I' empty query: ignored

    def begin(self, isolation=None):
        self.query("BEGIN" + (" ISOLATION LEVEL " + isolation if isolation else ""))

    def commit(self):
        self.query("COMMIT")

    def rollback(self):
        try:
            self.query("ROLLBACK")
        except (PgError, OSError):
            pass

    def close(self):
        try:
            self._send(b"X", b"")
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


def connect(host="localhost", port=5432, user="postgres", password="", database="postgres", timeout=60):
    conn = Connection(host, port, user, password, database, timeout)
    conn.query("SET standard_conforming_strings = on")
    return conn
