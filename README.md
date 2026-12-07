# AWS Cloud Discovery Chatbot

> Chatbot interno para descubrir recursos AWS de **toda la organización** (cualquier cuenta, cualquier antigüedad) preguntando en lenguaje natural. Bedrock traduce la pregunta a consultas de solo lectura sobre un **AWS Config aggregator**.

![AWS](https://img.shields.io/badge/AWS-Bedrock%20%7C%20Config%20%7C%20Lambda-orange) ![Runtime](https://img.shields.io/badge/Python-3.12-blue) ![Acceso](https://img.shields.io/badge/acceso-solo%20lectura-green) ![Uso](https://img.shields.io/badge/uso-interno%20QA%20%7C%20Cloud%20%7C%20Dev-lightgrey)

Estado: **PoC desplegada** (login funcionando con Cognito + IAM Identity Center). Audiencia: equipos técnicos internos.

## Tabla de contenidos
- [Qué problema resuelve](#qué-problema-resuelve)
- [Ejemplos de uso](#ejemplos-de-uso)
- [Arquitectura](#arquitectura)
- [Estructura del repositorio](#estructura-del-repositorio)
- [Despliegue](#despliegue)
- [Configuración](#configuración)
- [Seguridad](#seguridad)
- [Limitaciones conocidas](#limitaciones-conocidas)
- [Troubleshooting](#troubleshooting)

## Qué problema resuelve
Los usuarios solo ven en su portal de acceso las cuentas a las que tienen rol. Para saber *"¿existe un secreto/KMS/ECS/EC2 de hace años en otra cuenta?"* hoy no hay un punto único de consulta. Este bot consulta el inventario centralizado de AWS Config desde la cuenta **Security** (administradora delegada) y responde en español, sin dar acceso a las cuentas.

## Ejemplos de uso
- "¿Cuántos recursos hay por tipo en la organización?"
- "Instancias EC2 de la cuenta `123456789012` creadas antes de 2022"
- "Claves KMS sin rotación" / "Secretos de Secrets Manager por cuenta"
- "Dame la configuración completa de este bucket `...`"

El modelo elige entre 3 herramientas (todas de solo lectura): `query_resources` (SQL de AWS Config), `count_resources` y `get_resource_config`.

## Arquitectura
Diagrama editable: [`diagrams/arquitectura-discovery.drawio`](diagrams/arquitectura-discovery.drawio) (abrir en app.diagrams.net). Detalle en [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).

```
Usuario ─► CloudFront ─► S3 (web)            Cognito + Identity Center (us-east-1)
              │ /api/*                              ▲ login (OIDC/PKCE)
              ▼                                     │
        API Gateway HTTP API ──(JWT authorizer)─────┘
              ▼
        Lambda cloud-discovery-chatbot ──► Bedrock (Converse + tool use)
              ▼
        AWS Config aggregator (org, solo lectura)  ◄── cuentas miembro (Config recorder)
```

## Estructura del repositorio
```
backend/lambda_function.py      Lambda: bucle Bedrock Converse + 3 herramientas
infra/template.yaml             CloudFormation: S3+CloudFront(OAC), HTTP API + JWT authorizer, permisos
web/index.html                  Front del chat (login PKCE contra Cognito)
web/config.example.js           Config del front (copiar a config.js, no se versiona)
diagrams/arquitectura-discovery.drawio
docs/ARCHITECTURE.md            Componentes, IAM, datos, decisiones
CHANGELOG.md
```

## Despliegue
Región de los recursos: **us-west-2** (Cognito e Identity Center en us-east-1). Cuenta: **Security**.

1. **Prerrequisitos de Config** (una vez): Config habilitado en las cuentas miembro (Control Tower), cuenta Security registrada como administradora delegada de AWS Config y un **aggregator organizacional** (`org-config-aggregator`). El recorder debe grabar *todos los tipos soportados*.
2. **Lambda**: crear `cloud-discovery-chatbot` (Python 3.12, 256 MB, timeout 60 s) con `backend/lambda_function.py`, handler `lambda_function.lambda_handler`, y las variables de [Configuración](#configuración). Rol con los permisos de [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md#permisos-iam-de-la-lambda).
3. **Modelo**: habilitar el modelo en Bedrock (Model access) y poner su ID/inference profile en `MODEL_ID`. La PoC usa **Claude Haiku 5.5**.
4. **Stack del front y API**:
   ```bash
   aws cloudformation deploy --region us-west-2 \
     --stack-name cloud-discovery-chatbot \
     --template-file infra/template.yaml \
     --parameter-overrides UserPoolId=<us-east-1_XXXX> AppClientId=<client-id-publico> \
     --capabilities CAPABILITY_IAM
   ```
5. **Cognito**: agregar la URL de CloudFront (`CloudFrontDomain` del stack) como *Callback URL* y *Sign-out URL* del app client.
6. **Front**: `cp web/config.example.js web/config.js`, completar, y subir `web/index.html` + `web/config.js` al bucket `BucketName`; invalidar la caché de CloudFront.

## Configuración
Variables de entorno de la Lambda:

| Variable | Default | Descripción |
|---|---|---|
| `AGGREGATOR_NAME` | `org-config-aggregator` | Nombre del aggregator |
| `CONFIG_REGION` | `us-west-2` | Región del aggregator |
| `BEDROCK_REGION` | `us-west-2` | Región de Bedrock |
| `MODEL_ID` | Sonnet 4.5 (inference profile) | Modelo/inference profile habilitado en tu cuenta |
| `MAX_ROWS` | `100` | Máximo de filas por consulta |
| `ALLOW_ORIGIN` | `*` | Dominio de CloudFront (restringir en producción) |

## Seguridad
- Solo lectura: la Lambda rechaza todo lo que no empiece por `SELECT` y su rol no tiene permisos de escritura.
- Autenticación: JWT de Cognito (federado con IAM Identity Center) validado en API Gateway; S3 privado con OAC; throttling 5 rps / burst 10.
- Entradas acotadas: mensaje ≤ 2000 caracteres, historial ≤ 12 mensajes, resultados recortados a 20 000 caracteres antes de volver al modelo.
- **Ojo**: el bot ve el inventario de *toda* la organización. `get_resource_config` puede devolver configuración sensible (p. ej. variables de entorno de task definitions de ECS). Evaluar filtrar campos o limitar por perfil/cuenta antes de ampliar la audiencia.

## Limitaciones conocidas
- Solo aparece lo que el **recorder** de Config graba, en las regiones que el aggregator incluye.
- `resourceCreationTime` viene vacío en algunos tipos: filtrar por antigüedad no siempre funciona.
- Config devuelve el ID de cuenta, no el nombre (mejora posible: herramienta con `organizations:ListAccounts`).
- Recursos eliminados no aparecen en consultas normales; recursos muy nuevos pueden tardar minutos.
- Límite de integración de HTTP API: 30 s; consultas con muchas vueltas de herramientas pueden acercarse.

## Troubleshooting
| Síntoma | Causa probable |
|---|---|
| `AccessDeniedException` de Bedrock | Modelo no habilitado o `MODEL_ID` sin inference profile en la región |
| `NoSuchConfigurationAggregatorException` | `AGGREGATOR_NAME` / `CONFIG_REGION` incorrectos |
| El bot no ve un tipo de recurso | El recorder no lo graba (revisar Config > Settings) |
| 401 en `/api/chat` | Token vencido o `Audience`/`Issuer` del authorizer no coincide con el app client |
| Timeout 504 | Consulta demasiado amplia; pedir filtros por tipo/cuenta/región |

Más contexto en [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md). Historial de cambios en [`CHANGELOG.md`](CHANGELOG.md).

---
**Aviso:** proyecto de referencia de seguridad y gobernanza en AWS. No incluye identificadores reales (cuentas, user pools, app clients, URLs); usar `config.example.js` y parámetros de CloudFormation.
