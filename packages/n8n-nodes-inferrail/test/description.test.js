// The node's operations must call the credit routes the Inferrail origin actually serves (see
// hosted/budget_gateway/cohost.py), with the API key on every request. Run after `npm run build`.
const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');
const { Inferrail } = require('../dist/nodes/Inferrail/Inferrail.node.js');
const { InferrailApi } = require('../dist/credentials/InferrailApi.credentials.js');

const node = new Inferrail().description;
const ops = node.properties
	.filter((p) => p.name === 'operation')
	.flatMap((p) => p.options.map((o) => [p.displayOptions.show.resource[0], o.value, o.routing.request]));

test('each operation calls a served route', () => {
	const served = {
		'webPage/read': ['POST', '/read/credits/v1/page'],
		'package/check': ['POST', '/pkg/credits/v1/check'],
		'domain/lookup': ['POST', '/domain/credits/v1/lookup'],
		'workspace/get': ['GET', '/hosted/v1/workspace'],
	};
	assert.deepStrictEqual(
		Object.fromEntries(ops.map(([r, o, req]) => [`${r}/${o}`, [req.method, req.url]])),
		served,
	);
	const cohost = path.join(__dirname, '..', '..', '..', 'hosted', 'budget_gateway', 'cohost.py');
	if (fs.existsSync(cohost)) {
		const src = fs.readFileSync(cohost, 'utf8');
		for (const p of ['/credits/v1/page', '/credits{path}', '"/v1/check"', '"/v1/lookup"']) {
			assert.ok(src.includes(p), `cohost.py no longer serves ${p}`);
		}
	}
});

test('the API key goes on every request and the credential test is free', () => {
	const cred = new InferrailApi();
	assert.strictEqual(cred.authenticate.properties.headers.Authorization, '=Bearer {{$credentials.apiKey}}');
	assert.strictEqual(cred.test.request.url, '/hosted/v1/workspace');
	assert.strictEqual(node.requestDefaults.baseURL, '={{$credentials.baseUrl}}');
	assert.ok(node.usableAsTool);
});

test('package check sends the list the API expects', () => {
	const pkgs = node.properties.find((p) => p.name === 'packages');
	assert.strictEqual(pkgs.routing.send.property, 'packages');
	assert.strictEqual(pkgs.routing.send.value, '={{ $value.package }}');
	const fields = pkgs.options[0].values.map((v) => v.name);
	assert.deepStrictEqual(fields, ['ecosystem', 'name', 'version']);
});
