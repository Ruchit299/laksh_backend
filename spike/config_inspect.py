"""Inspect how backend/.env is parsed WITHOUT printing any credential value.

Reports only structural facts (present / quoted / whitespace / override) and
comparisons against the non-secret host, port and database name the user stated.
"""
import os
import re
import subprocess
import sys
from pathlib import Path

from dotenv import dotenv_values

from common import ROOT, Results, env

R = Results("config_inspect")

EXPECTED_HOST = "gateway01.ap-southeast-1.prod.aws.tidbcloud.com"  # stated by the user, not secret
EXPECTED_PORT = "4000"
EXPECTED_DB = "Laksh"


def main():
    env_path = ROOT / ".env"
    raw_lines = env_path.read_text(encoding="utf-8").splitlines()
    parsed = dotenv_values(env_path)  # parse result straight from the file, no OS env involved

    # 1. which file / other env files that could shadow it
    others = sorted(p.name for p in ROOT.glob(".env*")) + sorted(p.name for p in ROOT.parent.glob(".env*"))
    R.add("env file used", "INFO", f"{env_path.name} in backend/ ; other .env* files nearby: {others}")

    # 2. per-key structure
    for key in ("DB_HOST", "DB_PORT", "DB_USERNAME", "DB_PASSWORD", "DB_DATABASE"):
        line = next((l for l in raw_lines if re.match(rf"^\s*{key}\s*=", l)), None)
        if line is None:
            R.add(f"{key} present in file", "FAIL", "line not found")
            continue
        rhs = line.split("=", 1)[1]
        quote = "single" if rhs.strip().startswith("'") else "double" if rhs.strip().startswith('"') else "none"
        val = parsed.get(key) or ""
        facts = {
            "quoting in file": quote,
            "non-empty": bool(val),
            "leading/trailing whitespace after parse": val != val.strip(),
            "quote chars left inside value": ("'" in val or '"' in val),
            "contains '#' (inline-comment risk)": "#" in val,
            "contains '${' (dotenv interpolation risk)": "${" in val,
            "contains backslash": "\\" in val,
        }
        bad = facts["leading/trailing whitespace after parse"] or facts["quote chars left inside value"] or not facts["non-empty"]
        R.add(f"{key} parsed from file", "FAIL" if bad else "PASS", "; ".join(f"{k}={v}" for k, v in facts.items()))

    # 3. does the effective process environment equal the file? (load_dotenv never overrides existing OS vars)
    for key in ("DB_HOST", "DB_PORT", "DB_USERNAME", "DB_PASSWORD", "DB_DATABASE"):
        same = env(key) == (parsed.get(key) or "")
        R.add(f"{key}: effective env equals .env file", "PASS" if same else "FAIL", "identical" if same else "DIFFERENT - a system/user environment variable is overriding .env")

    # 4. non-secret values vs what the user stated
    R.add("host matches stated host", "PASS" if env("DB_HOST") == EXPECTED_HOST else "FAIL", f"{env('DB_HOST') == EXPECTED_HOST}")
    R.add("port matches stated port", "PASS" if env("DB_PORT") == EXPECTED_PORT else "FAIL", f"port={env('DB_PORT')!r}")
    R.add("database name matches", "PASS" if env("DB_DATABASE") == EXPECTED_DB else "FAIL", f"{env('DB_DATABASE') == EXPECTED_DB}")
    R.add("host is localhost/127.0.0.1?", "PASS" if env("DB_HOST") not in ("localhost", "127.0.0.1", "::1") else "FAIL", "remote host")

    # 5. username format: TiDB Cloud Starter expects '<prefix>.<user>'
    u = env("DB_USERNAME")
    m = re.fullmatch(r"([A-Za-z0-9]{8,20})\.([A-Za-z0-9_]+)", u)
    R.add("username has '<prefix>.<name>' shape", "PASS" if m else "FAIL", f"shape ok={bool(m)}, suffix is 'root'={bool(m and m.group(2) == 'root')}")
    R.add("password plausible", "PASS" if len(env('DB_PASSWORD')) >= 8 and env('DB_PASSWORD') == env('DB_PASSWORD').strip() else "FAIL", "length >= 8 and no stray whitespace")

    # 6. driver and TLS settings used by the spike
    out = subprocess.run([sys.executable, "-I", "-m", "pip", "list", "--disable-pip-version-check"], capture_output=True, text=True).stdout
    drivers = [l for l in out.splitlines() if re.match(r"(?i)(pymysql|mysql-connector|mysqlclient|sqlalchemy|aiomysql|asyncmy|cryptography|certifi)\b", l)]
    R.add("installed DB drivers / TLS libs", "INFO", " | ".join(" ".join(l.split()) for l in drivers))

    spike = Path(__file__).parent
    uses = []
    for p in list(spike.glob("*.py")) + list(ROOT.glob("*.py")):
        t = p.read_text(encoding="utf-8", errors="ignore")
        if "pymysql.connect" in t:
            uses.append(f"{p.name}: ssl_ca_certifi={'certifi.where()' in t}, hardcoded_host={'localhost' in t or '127.0.0.1' in t}")
    R.add("connection code in repo", "INFO", "; ".join(uses) if uses else "none found")

    # 7. OS-level proxy variables that could redirect traffic
    R.add("proxy env vars", "INFO", str({k: bool(os.environ.get(k)) for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")}))
    R.save()


if __name__ == "__main__":
    main()
