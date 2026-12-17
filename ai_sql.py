# -*- coding: utf-8 -*-
"""
Minutor AI — consultas SOMENTE LEITURA no banco do Protheus (comando `ai_sql_readonly`).

O Minutor (Investigador IA) envia um SELECT já validado lá; aqui ele é validado DE NOVO (defesa em
profundidade) e executado com um usuário de banco que o CLIENTE criou só com permissão de leitura.
As linhas voltam limitadas (max_rows) e convertidas para texto. Nada é gravado no banco.

config.json — seção opcional "database" (sem ela, o comando falha com "banco não configurado"):
  "database": {
    "engine": "mssql" | "oracle" | "postgres",
    "dsn": "...",            # mssql: string ODBC completa (pyodbc) | oracle: host:porta/servico | postgres: conninfo
    "user": "...", "password": "...",   # oracle/postgres (no mssql vão no dsn)
    "timeout_s": 30
  }
Drivers (instalar só o do banco do cliente): pyodbc (SQL Server) · oracledb (Oracle) · psycopg (PostgreSQL).
"""

import datetime
import decimal
import re
import time

FORBIDDEN = (
    "insert", "update", "delete", "merge", "upsert", "drop", "alter", "create", "truncate", "grant", "revoke",
    "exec", "execute", "call", "declare", "set", "into", "commit", "rollback", "savepoint", "lock", "copy",
    "vacuum", "analyze", "openrowset", "opendatasource", "openquery", "xp_", "sp_", "dbms_", "utl_", "bulk",
    "backup", "restore", "shutdown", "kill", "reconfigure", "attach", "detach", "pragma", "load_file", "outfile",
)
MAX_CELL = 2000


class ReadOnlyViolation(Exception):
    pass


def check_readonly(sql):
    s = (sql or "").strip()
    if not s:
        raise ReadOnlyViolation("consulta vazia")
    if len(s) > 8000:
        raise ReadOnlyViolation("consulta longa demais")
    if "--" in s or "/*" in s or "*/" in s or "#" in s:
        raise ReadOnlyViolation("comentários não são permitidos")
    if ";" in s:
        raise ReadOnlyViolation("apenas um comando por consulta")
    bare = re.sub(r"'(?:[^']|'')*'", "''", s)          # ignora o conteúdo de literais
    low = bare.lower()
    if not re.match(r"^\s*(select|with)\b", low):
        raise ReadOnlyViolation("apenas SELECT é permitido")
    for w in FORBIDDEN:
        pat = r"\b" + re.escape(w) + (r"" if w.endswith("_") else r"\b")
        if re.search(pat, low):
            raise ReadOnlyViolation(f"palavra não permitida: {w}")
    return s


def _cell(v):
    if v is None:
        return None
    if isinstance(v, (bytes, bytearray, memoryview)):
        b = bytes(v)
        try:
            v = b.decode("latin-1")
        except Exception:
            return f"<{len(b)} bytes>"
    if isinstance(v, (datetime.date, datetime.datetime, datetime.time)):
        return v.isoformat()
    if isinstance(v, decimal.Decimal):
        return str(v)
    if isinstance(v, (int, float, bool)):
        return v
    raw = str(v)
    s = raw.rstrip()                                     # campos CHAR do Protheus vêm com espaços à direita
    if s == "" and raw != "":
        return " "                                       # mantém o branco (ex.: D_E_L_E_T_ = ' ') distinto de NULL
    return s if len(s) <= MAX_CELL else s[:MAX_CELL] + "…"


def _connect(db):
    eng = (db.get("engine") or "").lower()
    to = int(db.get("timeout_s") or 30)
    if eng == "mssql":
        import pyodbc
        cn = pyodbc.connect(db["dsn"], timeout=to, autocommit=True, readonly=True)
        cn.timeout = to
        return cn, eng
    if eng == "oracle":
        import oracledb
        cn = oracledb.connect(user=db.get("user"), password=db.get("password"), dsn=db["dsn"])
        cn.call_timeout = to * 1000
        return cn, eng
    if eng == "postgres":
        import psycopg
        cn = psycopg.connect(db["dsn"], user=db.get("user"), password=db.get("password"), connect_timeout=to,
                             options=f"-c statement_timeout={to * 1000} -c default_transaction_read_only=on")
        cn.read_only = True
        return cn, eng
    raise RuntimeError(f"engine de banco não suportado: {eng or '(vazio)'}")


def run_readonly(config, params):
    """Executa o SELECT. Retorna dict {columns, rows, truncated, duration_ms}. Levanta exceção em erro."""
    db = (config or {}).get("database") or {}
    if not db.get("engine") or not db.get("dsn"):
        raise RuntimeError("banco não configurado no config.json do Connector (seção 'database')")
    sql = check_readonly(params.get("sql"))
    max_rows = max(1, min(1000, int(params.get("max_rows") or 200)))
    t0 = time.time()
    cn, eng = _connect(db)
    try:
        cur = cn.cursor()
        cur.execute(sql)
        cols = [d[0] for d in (cur.description or [])]
        raw = cur.fetchmany(max_rows + 1)
        truncated = len(raw) > max_rows
        rows = [[_cell(v) for v in r] for r in raw[:max_rows]]
        try:
            cn.rollback()                                  # garante que nada fica pendente
        except Exception:
            pass
    finally:
        try:
            cn.close()
        except Exception:
            pass
    return {"columns": cols, "rows": rows, "truncated": truncated, "duration_ms": int((time.time() - t0) * 1000), "engine": eng}
