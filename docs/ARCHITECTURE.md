# Arquitectura - Cloud Discovery Chatbot

Diagrama: [`../diagrams/arquitectura-discovery.drawio`](../diagrams/arquitectura-discovery.drawio)

## Diagrama (resumen)
```
            us-east-1                                  us-west-2 (cuenta Security)
 ┌──────────────────────────┐        ┌──────────────────────────────────────────────────────────┐
 │ IAM Identity Center (IdP)│        │ CloudFront ──► S3 privado (OAC)   [front]                │
 │ Cognito User Pool (OIDC) │◄──────►│     │ /api/*                                             │
 └──────────────────────────┘ login  │     ▼                                                    │
                                     │ API Gateway HTTP API (JWT authorizer Cognito)            │
                                     │     ▼                                                    │
                                     │ Lambda cloud-discovery-chatbot ──► Bedrock (Converse)    │
                                     │     ▼                                                    │
                                     │ AWS Config aggregator (org-config-aggregator)            │
                                     └──────────────────────────────────────────────────────────┘
        Cuenta management: AWS Organizations (delegación) + Control Tower  ──►  Config en cuentas miembro
```

## Flujo de una consulta
1. El usuario abre CloudFront y se autentica en Cognito (federado con Identity Center, PKCE).
2. El front llama `POST /api/chat` con el token en `Authorization`.
3. CloudFront enruta `/api/*` al origen API Gateway (sin caché, reenvía `Authorization`).
4. El JWT authorizer valida `Issuer` y `Audience` (app client).
5. La Lambda recibe `{message, history}`, y ejecuta el bucle Converse (máx. 6 iteraciones).
6. Bedrock decide qué herramienta invocar; la Lambda ejecuta la consulta sobre el aggregator.
7. El resultado (recortado) vuelve al modelo hasta obtener respuesta final: `{reply, history}`.

## Componentes
| Componente | Servicio | Propósito |
|---|---|---|
| Front | S3 privado + CloudFront (OAC) | Chat web estático |
| API | API Gateway HTTP API + JWT authorizer | Exposición autenticada de `POST /api/chat` (5 rps, burst 10) |
| Identidad | Cognito (us-east-1) + IAM Identity Center | Login corporativo |
| Cómputo | Lambda `cloud-discovery-chatbot` | Orquesta Bedrock y herramientas |
| IA | Amazon Bedrock (Converse + tool use) | Interpreta la pregunta y redacta la respuesta |
| Inventario | AWS Config aggregator organizacional | Fuente de verdad multi-cuenta/región |
| Gobierno | AWS Organizations + Control Tower (cuenta management) | Delegación de Config y recorder en miembros |

## Herramientas del modelo
| Herramienta | API de Config | Uso |
|---|---|---|
| `query_resources` | `SelectAggregateResourceConfig` | SQL `SELECT` con filtros por tipo, cuenta, tags, fecha |
| `count_resources` | `GetAggregateDiscoveredResourceCounts` | Conteos por tipo/cuenta/región para orientarse |
| `get_resource_config` | `GetAggregateResourceConfig` | Configuración completa de un recurso |

Salvaguardas: solo `SELECT`; `limit` ≤ `MAX_ROWS`; resultado ≤ 20 000 caracteres; `temperature=0`; historial saneado (solo texto, empieza en `user`).

## Permisos IAM de la Lambda
Todo solo lectura. Ajustar ARNs de Bedrock al inference profile y foundation model usados.
```json
{
  "Version": "2012-10-17",
  "Statement": [
    { "Effect": "Allow",
      "Action": ["config:SelectAggregateResourceConfig","config:GetAggregateResourceConfig",
                 "config:GetAggregateDiscoveredResourceCounts","config:ListAggregateDiscoveredResources"],
      "Resource": "*" },
    { "Effect": "Allow", "Action": "bedrock:InvokeModel",
      "Resource": ["<arn-inference-profile>", "<arn-foundation-model>"] }
  ]
}
```
Más `AWSLambdaBasicExecutionRole` para logs.

## Infraestructura como código
`infra/template.yaml` crea: bucket S3 privado (cifrado AES256, Block Public Access), OAC, política de bucket, HTTP API, JWT authorizer, integración AWS_PROXY (timeout 30 s), ruta `POST /api/chat`, stage `$default` con throttling, permiso de invocación y la distribución CloudFront (default → S3, `/api/*` → API sin caché). **La Lambda y su rol se crean aparte** (el stack la referencia por nombre). Salidas: `CloudFrontDomain`, `BucketName`, `DistributionId`, `ApiEndpoint`.

## Decisiones de diseño
| Decisión | Motivo |
|---|---|
| Config aggregator en vez de recorrer cuentas con roles | Una sola fuente, sin `AssumeRole` por cuenta, incluye recursos antiguos |
| Cuenta Security como delegada | Ya es la cuenta de herramientas de seguridad de la organización |
| Bedrock Converse + tool use | El modelo genera el SQL y encadena consultas; la Lambda impone límites |
| Modelo configurable por `MODEL_ID` | Cambiar entre Haiku/Sonnet sin redeploy de código (PoC: Haiku 5.5) |
| HTTP API + JWT authorizer | Más simple y barato que REST + authorizer propio |
| Reutilizar el app client de Cognito del proyecto de aislamiento EC2 | Un solo login corporativo; cada web con su CloudFront |

## Mejoras identificadas
- Herramienta de nombres de cuenta (`organizations:ListAccounts`) o diccionario ID→nombre.
- Filtrar campos sensibles en `get_resource_config` (env vars de ECS, etc.).
- Limitar qué cuentas puede consultar cada usuario/grupo.
- Respuesta en streaming o invocación asíncrona si las consultas superan los 30 s.
- Pasar la Lambda y su rol al mismo stack de CloudFormation.
