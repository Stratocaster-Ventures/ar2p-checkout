# Componentes previos y de terceros

Declaración para el Hackatón México 2026 (Reglas §9 y §10). Licencias leídas de los metadatos de los paquetes instalados
(`importlib.metadata`), de `extensions/thank-you-codi/package-lock.json` y de los repositorios de origen (15 dic 2026).

Todo el código de `ar2p` y `ar2p-checkout` se escribió durante el hackatón. No usamos código previo propio.

| Componente | Tipo | Licencia | Uso |
|---|---|---|---|
| `ar2p` (núcleo abierto, nuestro) | Propio, hecho en el hackatón | Apache-2.0 | Protocolo, servidor MCP, reglas de gasto, cliente de pey |
| `shopifyapp` 1.1.0 (Shopify) | Tercero | MIT | Autenticación de la app, webhooks, token exchange |
| `mcp` / `mcp-types` 2.3.0 | Tercero | MIT | Servidor MCP |
| `standardwebhooks` 1.3.0 | Tercero | MIT | Verificación de webhooks de pey |
| `aws-cdk-lib` 2.278.0, `constructs` 10.8.1, `boto3` 1.44.16 | Tercero | Apache-2.0 | Infraestructura y SDK de AWS |
| `aws-lambda-powertools` 3.41.0 | Tercero | MIT | Logs estructurados y métricas |
| `httpx` 0.29.0, `starlette` 1.10.0, `uvicorn` 0.55.0, `jinja2` 3.1.6 | Tercero | BSD-3-Clause | HTTP y páginas web |
| `python-multipart` 0.0.34, `tzdata` 2026.6 | Tercero | Apache-2.0 | Formularios, zonas horarias |
| `pydantic` 2.14.4, `PyJWT` 2.15.1, `argon2-cffi` 25.1.0 | Tercero | MIT | Validación, JWT, hash de códigos |
| `cryptography` 50.0.2 | Tercero | Apache-2.0 OR BSD-3-Clause | Firmas |
| AWS Lambda Web Adapter v1.1.0 (capa de Lambda de AWS) | Tercero | Apache-2.0 | Corre el servidor MCP y las páginas de reglas (uvicorn) dentro de Lambda |
| `@shopify/ui-extensions` 2026.10.0, `preact` 10.29.8, `@preact/signals` 2.11.4 | Tercero | MIT | Extensión de la página de agradecimiento (corre dentro de Shopify, no en nuestro backend) |
| App Bridge y Polaris (CDN de Shopify) | Tercero, cargado desde Shopify | Términos de Shopify | Página de la app en el admin |
| Especificación y esquemas UCP (ucp.dev, 2026-08-25) | Especificación de terceros | Apache-2.0 | Protocolo de checkout para agentes |
| Especificación OpenAPI de pey | Especificación de terceros | Publicada por pey para usar su API (sin licencia explícita) | Contrato del cliente de pey y pruebas |
| ElevenLabs (voces, música y efectos) | Medios generados por terceros, solo en el video | Términos de servicio de ElevenLabs | Voz y sonido del video |
| HyperFrames 0.10.x | Herramienta de terceros, solo para el video | Apache-2.0 | Render del video animado |
| GSAP 3.15.0 (cargado desde CDN) | Biblioteca de terceros, solo para el video | Licencia estándar de GSAP (sin costo) | Animaciones del video |
| Geist, Geist Mono, Space Grotesk | Tipografías de terceros | SIL OFL 1.1 | Tipografía del sitio y del video |

**Infraestructura.** Todo el backend corre en AWS (us-east-2), definido con AWS CDK en Python: AWS Lambda con
Python 3.12 detrás de API Gateway (HTTP API), DynamoDB, SQS con cola de errores, EventBridge Scheduler, Secrets
Manager y KMS. El servidor MCP y las páginas de reglas de gasto corren uvicorn dentro de Lambda con la capa AWS
Lambda Web Adapter.

**Relación entre repos.** `ar2p-checkout` (todos los derechos reservados) incluye la biblioteca `ar2p` (Apache-2.0)
al construir el paquete de Lambda, y llama a la plataforma `ar2p` en tiempo de ejecución solo para los pagos de agentes. El cobro en el checkout
(método de pago, webhooks de pey, página de agradecimiento) no depende de la plataforma.

**Excepciones declaradas.** La extensión de la página de agradecimiento (Preact/TypeScript) la construye Shopify CLI
y la aloja Shopify. App Bridge y Polaris se cargan desde el CDN de Shopify.

**Dominio.** El DNS de ar2p.dev y app.ar2p.dev se administra en Vercel. https://ar2p.dev sirve archivos estáticos
alojados en Vercel: los esquemas JSON publicados del handler y del mandato (carpeta `spec/`, índice en /spec) y el
video de la demo; la raíz redirige al sitio en app.ar2p.dev. No es parte del backend de AWS del bounty. app.ar2p.dev apunta a API Gateway en AWS.
