import { NodeConnectionTypes, type INodeType, type INodeTypeDescription } from 'n8n-workflow';

const show = (resource: string) => ({ show: { resource: [resource] } });

export class Inferrail implements INodeType {
	description: INodeTypeDescription = {
		displayName: 'Inferrail',
		name: 'inferrail',
		icon: { light: 'file:inferrail.svg', dark: 'file:inferrail.dark.svg' },
		group: ['transform'],
		version: 1,
		subtitle: '={{$parameter["operation"] + ": " + $parameter["resource"]}}',
		description:
			'Read web pages as clean markdown, check packages for known vulnerabilities and look up domains. Pay per delivered result from prepaid credits.',
		defaults: {
			name: 'Inferrail',
		},
		usableAsTool: true,
		inputs: [NodeConnectionTypes.Main],
		outputs: [NodeConnectionTypes.Main],
		credentials: [{ name: 'inferrailApi', required: true }],
		requestDefaults: {
			baseURL: '={{$credentials.baseUrl}}',
			headers: {
				Accept: 'application/json',
				'Content-Type': 'application/json',
			},
		},
		properties: [
			{
				displayName: 'Resource',
				name: 'resource',
				type: 'options',
				noDataExpression: true,
				options: [
					{ name: 'Web Page', value: 'webPage' },
					{ name: 'Package', value: 'package' },
					{ name: 'Domain', value: 'domain' },
					{ name: 'Workspace', value: 'workspace' },
				],
				default: 'webPage',
			},

			// Web page
			{
				displayName: 'Operation',
				name: 'operation',
				type: 'options',
				noDataExpression: true,
				displayOptions: show('webPage'),
				options: [
					{
						name: 'Read',
						value: 'read',
						action: 'Read a web page as markdown',
						description:
							'Fetch a public web page or PDF and return clean markdown with its metadata (2 credits, only when delivered)',
						routing: { request: { method: 'POST', url: '/read/credits/v1/page' } },
					},
				],
				default: 'read',
			},
			{
				displayName: 'URL',
				name: 'url',
				type: 'string',
				default: '',
				required: true,
				placeholder: 'https://example.com/article',
				description: 'Public http(s) URL to read',
				displayOptions: show('webPage'),
				routing: { send: { type: 'body', property: 'url' } },
			},

			// Package
			{
				displayName: 'Operation',
				name: 'operation',
				type: 'options',
				noDataExpression: true,
				displayOptions: show('package'),
				options: [
					{
						name: 'Check',
						value: 'check',
						action: 'Check packages for vulnerabilities',
						description:
							'Check up to 20 package versions against OSV.dev (2 credits per check, only when delivered)',
						routing: { request: { method: 'POST', url: '/pkg/credits/v1/check' } },
					},
				],
				default: 'check',
			},
			{
				displayName: 'Packages',
				name: 'packages',
				type: 'fixedCollection',
				typeOptions: { multipleValues: true },
				default: {},
				required: true,
				placeholder: 'Add Package',
				description: 'Package versions to check (1-20)',
				displayOptions: show('package'),
				options: [
					{
						displayName: 'Package',
						name: 'package',
						values: [
							{
								displayName: 'Ecosystem',
								name: 'ecosystem',
								type: 'options',
								default: 'npm',
								options: [
									{ name: 'Crates.io', value: 'crates.io' },
									{ name: 'Go', value: 'Go' },
									{ name: 'Maven', value: 'Maven' },
									{ name: 'Npm', value: 'npm' },
									{ name: 'NuGet', value: 'NuGet' },
									{ name: 'Packagist', value: 'Packagist' },
									{ name: 'PyPI', value: 'PyPI' },
									{ name: 'RubyGems', value: 'RubyGems' },
								],
							},
							{
								displayName: 'Name',
								name: 'name',
								type: 'string',
								default: '',
								placeholder: 'lodash',
							},
							{
								displayName: 'Version',
								name: 'version',
								type: 'string',
								default: '',
								placeholder: '4.17.15',
							},
						],
					},
				],
				routing: {
					send: { type: 'body', property: 'packages', value: '={{ $value.package }}' },
				},
			},

			// Domain
			{
				displayName: 'Operation',
				name: 'operation',
				type: 'options',
				noDataExpression: true,
				displayOptions: show('domain'),
				options: [
					{
						name: 'Lookup',
						value: 'lookup',
						action: 'Look up a domain',
						description:
							'DNS records, SPF/DMARC policy and RDAP registration for one domain (2 credits, only when delivered)',
						routing: { request: { method: 'POST', url: '/domain/credits/v1/lookup' } },
					},
				],
				default: 'lookup',
			},
			{
				displayName: 'Domain',
				name: 'domain',
				type: 'string',
				default: '',
				required: true,
				placeholder: 'example.com',
				displayOptions: show('domain'),
				routing: { send: { type: 'body', property: 'domain' } },
			},
			{
				displayName: 'Include Registration',
				name: 'registration',
				type: 'boolean',
				default: true,
				description: 'Whether to include registrar, dates and status from RDAP',
				displayOptions: show('domain'),
				routing: { send: { type: 'body', property: 'registration' } },
			},

			// Workspace
			{
				displayName: 'Operation',
				name: 'operation',
				type: 'options',
				noDataExpression: true,
				displayOptions: show('workspace'),
				options: [
					{
						name: 'Get Balance',
						value: 'get',
						action: 'Get the credit balance',
						description: 'Credits remaining on this API key (free)',
						routing: { request: { method: 'GET', url: '/hosted/v1/workspace' } },
					},
				],
				default: 'get',
			},
		],
	};
}
