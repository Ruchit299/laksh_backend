// Credential-free TCP probe using Node's own network stack (the same stack mysql2 uses).
// Usage: node tcp_probe.mjs <host> <port> [<port> ...]
// For each port: connects by HOSTNAME (as mysql2 does) and by each resolved IP.
// If the port answers, reads only the unauthenticated MySQL greeting. Sends nothing.
import net from 'node:net';
import dns from 'node:dns/promises';

const [host, ...ports] = process.argv.slice(2);
if (!host || ports.length === 0) {
  console.log('usage: node tcp_probe.mjs <host> <port> [<port> ...]');
  process.exit(2);
}

function probe(target, port) {
  return new Promise((resolve) => {
    const t0 = performance.now();
    const s = net.connect({ host: target, port: Number(port), timeout: 8000 });
    const done = (state, extra = '') => {
      s.destroy();
      resolve(`${state} in ${Math.round(performance.now() - t0)} ms ${extra}`.trim());
    };
    s.once('connect', () => {
      const chunks = [];
      s.setTimeout(5000);
      s.once('data', (d) => {
        if (d.length > 5 && d[4] === 0x0a) {
          const ver = d.subarray(5, d.indexOf(0, 5)).toString('ascii');
          done('CONNECTED', `| MySQL greeting: ${ver}`);
        } else {
          done('CONNECTED', `| ${d.length} bytes, not a MySQL v10 greeting`);
        }
      });
      s.once('timeout', () => done('CONNECTED', '| no greeting within 5 s'));
    });
    s.once('timeout', () => done('TIMEOUT'));
    s.once('error', (e) => done('ERROR', `| ${e.code ?? e.name}`));
  });
}

const ips = (await dns.lookup(host, { all: true, family: 4 })).map((r) => r.address);
console.log(`node ${process.version} | resolved ${ips.length} IPv4 address(es): ${ips.join(', ')}`);
for (const port of ports) {
  console.log(`port ${port} via hostname : ${await probe(host, port)}`);
  for (const ip of ips) console.log(`port ${port} via ${ip}: ${await probe(ip, port)}`);
}
