// READ-ONLY staged TiDB diagnostic that mirrors the existing Node project's connection logic.
//
// It reads the other project's .env WITHOUT touching process.env or any file, applies the
// same clean()/defaults as src/config/dbConnect.ts, and connects with mysql2 using the same
// options Sequelize passes (host, port, user, password, database, ssl, connectTimeout).
// Executes only SELECT / SHOW. Never prints credentials.
//
// Usage: node tidb_node_diag.mjs "<path to Node project folder>"
import { createRequire } from 'node:module';
import fs from 'node:fs';
import path from 'node:path';
import net from 'node:net';
import dns from 'node:dns/promises';

const projectDir = process.argv[2];
if (!projectDir) { console.log('usage: node tidb_node_diag.mjs <project dir>'); process.exit(2); }

const require = createRequire(path.join(projectDir, 'package.json'));
const dotenv = require('dotenv');
const mysql = require('mysql2/promise');

const env = dotenv.parse(fs.readFileSync(path.join(projectDir, '.env')));   // no process.env side effects
const clean = (v) => (v ? v.trim().replace(/^['"]|['"]$/g, '').trim() : undefined);   // same as dbConnect.ts

const DB_NAME = clean(env.DB_DBNAME) ?? clean(env.DB_DATABASE) ?? 'task_TS';
const DB_USER = clean(env.DB_USERNAME) ?? 'root';
const DB_PASS = clean(env.DB_PASSWORD) ?? 'root';
const DB_HOST = clean(env.DB_HOST) ?? 'localhost';
const DB_PORT = env.DB_PORT ? Number(clean(env.DB_PORT)) : undefined;
const isLocalHost = (h) => h === 'localhost' || h === '127.0.0.1' || h.startsWith('10.') || h.startsWith('192.168.') || h.startsWith('172.');
const PORT = DB_PORT ?? 3306;   // mysql2 default when Sequelize passes no port

const secrets = [DB_USER, DB_PASS].filter((s) => s && s.length >= 4);
const redact = (t) => { let s = String(t ?? ''); for (const x of secrets) s = s.split(x).join('<secret>'); return s.split(DB_HOST).join('<host>'); };
const say = (stage, status, detail = '') => console.log(`[${status.padEnd(7)}] ${stage}: ${redact(detail)}`);

// ---- S1 CONFIG ------------------------------------------------------------------------
say('S1 config', 'INFO', `host=${DB_HOST} | port=${PORT} (${DB_PORT ? 'from DB_PORT' : 'DB_PORT NOT SET -> mysql2 default'}) | database=${DB_NAME} | dialect=${clean(env.DB_DIALECT) ?? 'mysql(default)'}`);
say('S1 config', 'INFO', `username shape '<prefix>.<name>'=${/^[A-Za-z0-9]{8,20}\.[A-Za-z0-9_]+$/.test(DB_USER)} | password set=${!!clean(env.DB_PASSWORD)} | local-host rule -> TLS ${isLocalHost(DB_HOST) ? 'OFF' : 'ON'}`);
if (isLocalHost(DB_HOST)) { say('S1 config', 'STOP', 'host is a local/private address; this is not the TiDB configuration'); process.exit(1); }

// ---- S2 DNS ---------------------------------------------------------------------------
let ips = [];
try { ips = (await dns.lookup(DB_HOST, { all: true, family: 4 })).map((r) => r.address); say('S2 DNS', 'PASS', ips.join(', ')); }
catch (e) { say('S2 DNS', 'FAIL', `${e.code ?? e.name}`); process.exit(1); }

// ---- S3 TCP + unauthenticated greeting ---------------------------------------------------
const tcp = (host) => new Promise((resolve) => {
  const t0 = performance.now();
  const s = net.connect({ host, port: PORT, timeout: 8000 });
  const end = (st, d) => { s.destroy(); resolve([st, `${d} (${Math.round(performance.now() - t0)} ms)`]); };
  s.once('connect', () => { s.setTimeout(5000); s.once('data', (b) => end('PASS', b.length > 5 && b[4] === 10 ? `connected, greeting ${b.subarray(5, b.indexOf(0, 5)).toString('ascii')}` : 'connected, no MySQL greeting')); s.once('timeout', () => end('FAIL', 'connected, no greeting')); });
  s.once('timeout', () => end('FAIL', 'TIMEOUT'));
  s.once('error', (e) => end('FAIL', e.code ?? e.name));
});
let anyOpen = false;
for (const ip of ips) { const [st, d] = await tcp(ip); say(`S3 TCP ${ip}:${PORT}`, st, d); anyOpen ||= st === 'PASS'; }
if (!anyOpen) { say('S4-S6', 'SKIPPED', 'no TCP connection possible'); process.exit(1); }

// ---- S4 TLS + AUTH + DB selection (exactly the project's options) -------------------------
const classify = (e) => {
  const c = e.code ?? '';
  if (['ENOTFOUND', 'EAI_AGAIN'].includes(c)) return 'DNS';
  if (['ECONNREFUSED', 'ETIMEDOUT', 'ECONNRESET', 'EHOSTUNREACH', 'ENETUNREACH'].includes(c)) return 'TCP';
  if (/CERT|SSL|TLS|SELF_SIGNED|LEAF_SIGNATURE|ALTNAME|HANDSHAKE/i.test(c + ' ' + (e.message ?? ''))) return 'TLS';
  if (c === 'ER_ACCESS_DENIED_ERROR' || e.errno === 1045) return 'AUTHENTICATION';
  if (c === 'ER_BAD_DB_ERROR' || e.errno === 1049 || c === 'ER_DBACCESS_DENIED_ERROR' || e.errno === 1044) return 'DATABASE SELECTION';
  return 'UNCLASSIFIED';
};
let conn;
try {
  conn = await mysql.createConnection({
    host: DB_HOST, port: PORT, user: DB_USER, password: DB_PASS, database: DB_NAME,
    connectTimeout: 20000,
    ssl: { minVersion: 'TLSv1.2', rejectUnauthorized: true },   // identical to dbConnect.ts:33-36
  });
  say('S4 TLS+AUTH+DATABASE', 'PASS', `connected; TLS certificate chain verified (rejectUnauthorized=true), authenticated, database '${DB_NAME}' selected`);
} catch (e) {
  say('S4 TLS+AUTH+DATABASE', 'FAIL', `layer=${classify(e)} | code=${e.code} errno=${e.errno} sqlState=${e.sqlState} | ${String(e.message).slice(0, 200)}`);
  process.exit(1);
}

// ---- S5 SQL (read-only) ----------------------------------------------------------------
const q = async (label, sql) => { try { const [rows] = await conn.query(sql); say(label, 'PASS', JSON.stringify(rows).slice(0, 400)); return rows; } catch (e) { say(label, 'FAIL', `${e.code} | ${String(e.message).slice(0, 200)}`); return []; } };
await q('S5a SELECT 1', 'SELECT 1 AS ok');
await q('S5b database + version', 'SELECT DATABASE() AS db, VERSION() AS version');
await q('S5c TLS in use', "SHOW STATUS LIKE 'Ssl_cipher'");
await q('S5d foreign key support', "SHOW VARIABLES LIKE 'tidb_enable_foreign_key'");
await q('S5e schemas visible to this user', 'SELECT SCHEMA_NAME FROM information_schema.SCHEMATA ORDER BY 1');
await q('S5f tables in Laksh', "SELECT COUNT(*) AS tables_in_Laksh FROM information_schema.TABLES WHERE TABLE_SCHEMA = 'Laksh'");
await q(`S5g tables in ${DB_NAME}`, `SELECT TABLE_NAME FROM information_schema.TABLES WHERE TABLE_SCHEMA = '${DB_NAME.replace(/'/g, '')}' ORDER BY 1`);
await conn.end();
