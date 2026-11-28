import type {
	IAuthenticateGeneric,
	Icon,
	ICredentialTestRequest,
	ICredentialType,
	INodeProperties,
} from 'n8n-workflow';

export class InferrailApi implements ICredentialType {
	name = 'inferrailApi';

	displayName = 'Inferrail API';

	icon: Icon = {
		light: 'file:../nodes/Inferrail/inferrail.svg',
		dark: 'file:../nodes/Inferrail/inferrail.dark.svg',
	};

	documentationUrl =
		'https://github.com/domondi1/inferrail/tree/main/packages/n8n-nodes-inferrail#credentials';

	properties: INodeProperties[] = [
		{
			displayName: 'API Key',
			name: 'apiKey',
			type: 'string',
			typeOptions: { password: true },
			required: true,
			default: '',
			description:
				'Your Inferrail workspace key (starts with irw_). Create one and fund it by card at https://inferrail-cost-gateway.onrender.com/hosted/v1/start',
		},
		{
			displayName: 'Base URL',
			name: 'baseUrl',
			type: 'string',
			default: 'https://inferrail-cost-gateway.onrender.com',
			description: 'Leave as is unless you were given another Inferrail endpoint',
		},
	];

	authenticate: IAuthenticateGeneric = {
		type: 'generic',
		properties: {
			headers: {
				Authorization: '=Bearer {{$credentials.apiKey}}',
				'x-inferrail-source': 'n8n',
			},
		},
	};

	test: ICredentialTestRequest = {
		request: {
			baseURL: '={{$credentials.baseUrl}}',
			url: '/hosted/v1/workspace',
		},
	};
}
