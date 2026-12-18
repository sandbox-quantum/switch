// Writes a throwaway Google service-account key whose token_uri is the stub, so a
// CLI that mints its own Vertex token gets a fake one. Made fresh on every run;
// nothing real is in it.  node fake-sa.mjs <file> <stub base URL>
import { generateKeyPairSync } from 'node:crypto';
import { writeFileSync } from 'node:fs';

const [file, stub] = process.argv.slice(2);
const { privateKey } = generateKeyPairSync('rsa', { modulusLength: 2048 });
writeFileSync(
  file,
  JSON.stringify({
    type: 'service_account',
    project_id: 'stub-project',
    private_key_id: 'stub',
    private_key: privateKey.export({ type: 'pkcs8', format: 'pem' }),
    client_email: 'stub@stub-project.iam.gserviceaccount.com',
    client_id: '0',
    token_uri: `${stub}/token`,
  }),
  { mode: 0o600 }
);
