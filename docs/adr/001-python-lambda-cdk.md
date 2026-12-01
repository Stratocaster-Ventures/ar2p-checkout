# 001: Python Lambdas, API Gateway, DynamoDB, all through CDK

Status: accepted (Nov 30, 2026)

The Pey bounty requires AWS CDK for every resource, Lambda + API Gateway with Python functions, and DynamoDB for
storage. So the backend is Python 3.12 on Lambda, not a Node server. The only TypeScript is the SDK (a library,
never deployed) and, in `ar2p-checkout`, the Shopify-hosted checkout extension. Both are declared as exceptions in
the submission.
