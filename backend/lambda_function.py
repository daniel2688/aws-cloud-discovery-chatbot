"""
Chatbot de discovery de recursos cloud (AWS Config aggregator + Amazon Bedrock).

Cuenta: Security (administradora delegada de AWS Config).
Flujo: API Gateway (proxy) -> esta Lambda -> Bedrock Converse con tool use
       -> herramientas que consultan el aggregator de AWS Config (solo lectura).

Variables de entorno:
  AGGREGATOR_NAME   nombre del aggregator           (default: org-config-aggregator)
  CONFIG_REGION     region donde vive el aggregator (default: us-west-2)
  BEDROCK_REGION    region de Bedrock               (default: us-west-2)
  MODEL_ID          modelo o inference profile      (default abajo; ajusta al que tengas habilitado)
  MAX_ROWS          maximo de filas por consulta    (default: 100)

Permisos IAM del rol de la Lambda (todo solo lectura):
  config:SelectAggregateResourceConfig
  config:GetAggregateResourceConfig
  config:GetAggregateDiscoveredResourceCounts
  config:ListAggregateDiscoveredResources
  bedrock:InvokeModel  (sobre el inference profile y el foundation model usados)
  logs:CreateLogGroup / CreateLogStream / PutLogEvents

Request  (POST): {"message": "texto", "history": [...]}   # history opcional
Response (200) : {"reply": "texto", "history": [...]}
Timeout recomendado de la Lambda: 60 s (API Gateway REST corta a los 29 s;
si hace falta mas, usa Function URL o API Gateway HTTP API con streaming).
"""

import json
import logging
import os

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

logger = logging.getLogger()
logger.setLevel(logging.INFO)

AGGREGATOR_NAME = os.environ.get("AGGREGATOR_NAME", "org-config-aggregator")
CONFIG_REGION = os.environ.get("CONFIG_REGION", "us-west-2")
BEDROCK_REGION = os.environ.get("BEDROCK_REGION", "us-west-2")
MODEL_ID = os.environ.get("MODEL_ID", "us.anthropic.claude-sonnet-4-5-20250929-v1:0")
MAX_ROWS = int(os.environ.get("MAX_ROWS", "100"))

MAX_TURNS = 6                 # iteraciones maximas del bucle de herramientas
MAX_TOOL_CHARS = 20000        # recorte del resultado que se devuelve al modelo
MAX_HISTORY_MESSAGES = 12     # mensajes de historial que se aceptan del cliente

_retry = Config(retries={"max_attempts": 3, "mode": "standard"}, read_timeout=55)
config_client = boto3.client("config", region_name=CONFIG_REGION, config=_retry)
bedrock = boto3.client("bedrock-runtime", region_name=BEDROCK_REGION, config=_retry)

CORS_HEADERS = {
    "Content-Type": "application/json",
    "Access-Control-Allow-Origin": os.environ.get("ALLOW_ORIGIN", "*"),
    "Access-Control-Allow-Headers": "Content-Type,Authorization",
    "Access-Control-Allow-Methods": "POST,OPTIONS",
}

SYSTEM_PROMPT = """Eres un asistente de discovery de recursos cloud de AWS para una organizacion con muchas cuentas.
Respondes en espanol, de forma breve y clara. Solo tienes acceso de LECTURA a AWS Config (aggregator).

Herramientas:
- query_resources: ejecuta una consulta SQL de AWS Config (Advanced Query) sobre el aggregator.
- count_resources: cuenta recursos agrupados por tipo, cuenta o region.
- get_resource_config: trae la configuracion completa de UN recurso.

Reglas para query_resources (sintaxis de AWS Config, solo SELECT):
- Campos habiles: resourceId, resourceName, resourceType, accountId, awsRegion, availabilityZone,
  resourceCreationTime, configurationItemCaptureTime, tags, configuration.<campo>, supplementaryConfiguration.<campo>.
- Ejemplo: SELECT resourceId, resourceName, accountId, awsRegion, resourceCreationTime
           WHERE resourceType = 'AWS::EC2::Instance' AND resourceCreationTime < '2022-01-01T00:00:00.000Z'
- Para buscar por nombre usa resourceName LIKE '%texto%'. Para etiquetas: tags.tag = 'clave=valor'.
- Para conteos usa GROUP BY / COUNT(*). Siempre incluye LIMIT razonable.
- Los tipos de recurso tienen formato AWS::Servicio::Recurso (AWS::EC2::Instance, AWS::S3::Bucket,
  AWS::RDS::DBInstance, AWS::Lambda::Function, AWS::DynamoDB::Table, AWS::EKS::Cluster, etc.).

Comportamiento:
- Si el usuario no precisa tipo, cuenta o region, primero usa count_resources para orientarte; no adivines.
- Si una consulta falla, corrige la sintaxis y reintenta una vez.
- Presenta resultados en tablas o listas cortas; indica el total encontrado y si el resultado fue recortado.
- Los datos son tan recientes como la ultima captura de AWS Config; si un recurso muy nuevo no aparece, dilo.
- No inventes recursos ni datos. Si no hay resultados, dilo claramente.
- No puedes modificar ni eliminar nada; si lo piden, explica que este asistente es solo de consulta."""

TOOL_CONFIG = {
    "tools": [
        {
            "toolSpec": {
                "name": "query_resources",
                "description": "Ejecuta una consulta SQL de AWS Config (SELECT ... WHERE ... GROUP BY ... LIMIT) "
                               "sobre el aggregator de toda la organizacion.",
                "inputSchema": {"json": {
                    "type": "object",
                    "properties": {
                        "expression": {"type": "string", "description": "Consulta SQL de AWS Config, solo SELECT."},
                        "limit": {"type": "integer", "description": "Maximo de filas a devolver (por defecto 50)."},
                    },
                    "required": ["expression"],
                }},
            }
        },
        {
            "toolSpec": {
                "name": "count_resources",
                "description": "Cuenta recursos descubiertos en el aggregator, agrupados por RESOURCE_TYPE, "
                               "ACCOUNT_ID o AWS_REGION, con filtros opcionales.",
                "inputSchema": {"json": {
                    "type": "object",
                    "properties": {
                        "group_by": {"type": "string", "enum": ["RESOURCE_TYPE", "ACCOUNT_ID", "AWS_REGION"]},
                        "resource_type": {"type": "string", "description": "Ej: AWS::EC2::Instance"},
                        "account_id": {"type": "string", "description": "ID de cuenta de 12 digitos"},
                        "region": {"type": "string", "description": "Ej: us-west-2"},
                    },
                }},
            }
        },
        {
            "toolSpec": {
                "name": "get_resource_config",
                "description": "Obtiene la configuracion completa de un recurso especifico.",
                "inputSchema": {"json": {
                    "type": "object",
                    "properties": {
                        "resource_type": {"type": "string"},
                        "resource_id": {"type": "string"},
                        "account_id": {"type": "string"},
                        "region": {"type": "string"},
                    },
                    "required": ["resource_type", "resource_id", "account_id", "region"],
                }},
            }
        },
    ]
}


# --------------------------------------------------------------------------- #
# Herramientas (solo lectura sobre el aggregator)
# --------------------------------------------------------------------------- #
def tool_query_resources(expression: str, limit: int = 50) -> dict:
    expr = (expression or "").strip().rstrip(";")
    if not expr.lower().startswith("select"):
        return {"error": "Solo se permiten consultas SELECT."}

    limit = max(1, min(int(limit or 50), MAX_ROWS))
    rows, token = [], None
    while len(rows) < limit:
        kwargs = {
            "Expression": expr,
            "ConfigurationAggregatorName": AGGREGATOR_NAME,
            "Limit": min(100, limit - len(rows)),
        }
        if token:
            kwargs["NextToken"] = token
        resp = config_client.select_aggregate_resource_config(**kwargs)
        rows.extend(json.loads(r) for r in resp.get("Results", []))
        token = resp.get("NextToken")
        if not token:
            break

    return {"rows": rows, "returned": len(rows), "truncated": bool(token)}


def tool_count_resources(group_by=None, resource_type=None, account_id=None, region=None) -> dict:
    kwargs = {"ConfigurationAggregatorName": AGGREGATOR_NAME, "Limit": 100}
    filters = {}
    if resource_type:
        filters["ResourceType"] = resource_type
    if account_id:
        filters["AccountId"] = account_id
    if region:
        filters["Region"] = region
    if filters:
        kwargs["Filters"] = filters
    if group_by:
        kwargs["GroupByKey"] = group_by

    groups, total, token = [], None, None
    while True:
        if token:
            kwargs["NextToken"] = token
        resp = config_client.get_aggregate_discovered_resource_counts(**kwargs)
        total = resp.get("TotalResourceCount", total)
        groups.extend(resp.get("GroupedResourceCounts", []))
        token = resp.get("NextToken")
        if not token or len(groups) >= 500:
            break

    groups.sort(key=lambda g: g.get("ResourceCount", 0), reverse=True)
    return {"total": total, "group_by": group_by, "groups": groups[:100], "truncated": len(groups) > 100}


def tool_get_resource_config(resource_type, resource_id, account_id, region) -> dict:
    resp = config_client.get_aggregate_resource_config(
        ConfigurationAggregatorName=AGGREGATOR_NAME,
        ResourceIdentifier={
            "SourceAccountId": account_id,
            "SourceRegion": region,
            "ResourceId": resource_id,
            "ResourceType": resource_type,
        },
    )
    item = resp["ConfigurationItem"]
    return {
        "resourceId": item.get("resourceId"),
        "resourceName": item.get("resourceName"),
        "resourceType": item.get("resourceType"),
        "accountId": item.get("accountId"),
        "awsRegion": item.get("awsRegion"),
        "arn": item.get("arn"),
        "resourceCreationTime": item.get("resourceCreationTime"),
        "configurationItemCaptureTime": item.get("configurationItemCaptureTime"),
        "configurationItemStatus": item.get("configurationItemStatus"),
        "tags": item.get("tags"),
        "configuration": item.get("configuration"),
    }


TOOLS = {
    "query_resources": tool_query_resources,
    "count_resources": tool_count_resources,
    "get_resource_config": tool_get_resource_config,
}


def run_tool(name: str, args: dict):
    """Ejecuta una herramienta y devuelve (texto, estado)."""
    fn = TOOLS.get(name)
    if not fn:
        return json.dumps({"error": f"Herramienta desconocida: {name}"}), "error"
    try:
        result = fn(**(args or {}))
        status = "error" if isinstance(result, dict) and "error" in result else "success"
    except ClientError as e:
        err = e.response.get("Error", {})
        logger.warning("Config error en %s: %s", name, err)
        result = {"error": f"{err.get('Code')}: {err.get('Message')}"}
        status = "error"
    except Exception as e:  # noqa: BLE001
        logger.exception("Fallo en herramienta %s", name)
        result = {"error": str(e)}
        status = "error"

    text = json.dumps(result, default=str, ensure_ascii=False)
    if len(text) > MAX_TOOL_CHARS:
        text = text[:MAX_TOOL_CHARS] + '... [resultado recortado; pide un filtro mas especifico]'
    return text, status


# --------------------------------------------------------------------------- #
# Bucle de conversacion con Bedrock (Converse + tool use)
# --------------------------------------------------------------------------- #
def sanitize_history(history) -> list:
    """Acepta solo turnos de texto {role, content:[{text}]} enviados por el cliente."""
    clean = []
    for m in (history or [])[-MAX_HISTORY_MESSAGES:]:
        role = m.get("role")
        text = "".join(b.get("text", "") for b in m.get("content", []) if isinstance(b, dict))
        if role in ("user", "assistant") and text.strip():
            clean.append({"role": role, "content": [{"text": text}]})
    # Converse exige que el primer mensaje sea del usuario
    while clean and clean[0]["role"] != "user":
        clean.pop(0)
    return clean


def chat(user_message: str, history: list) -> tuple[str, list]:
    base = sanitize_history(history)
    messages = base + [{"role": "user", "content": [{"text": user_message}]}]
    reply = ""

    for _ in range(MAX_TURNS):
        resp = bedrock.converse(
            modelId=MODEL_ID,
            system=[{"text": SYSTEM_PROMPT}],
            messages=messages,
            toolConfig=TOOL_CONFIG,
            inferenceConfig={"maxTokens": 2000, "temperature": 0},
        )
        msg = resp["output"]["message"]
        messages.append(msg)

        if resp.get("stopReason") != "tool_use":
            reply = "".join(b.get("text", "") for b in msg["content"])
            break

        results = []
        for block in msg["content"]:
            if "toolUse" in block:
                tu = block["toolUse"]
                logger.info("tool=%s input=%s", tu["name"], json.dumps(tu["input"], ensure_ascii=False))
                text, status = run_tool(tu["name"], tu["input"])
                results.append({"toolResult": {
                    "toolUseId": tu["toolUseId"],
                    "content": [{"text": text}],
                    "status": status,
                }})
        messages.append({"role": "user", "content": results})
    else:
        reply = ("No pude completar la consulta en el numero maximo de pasos. "
                 "Intenta con una pregunta mas especifica (tipo de recurso, cuenta o region).")

    new_history = base + [
        {"role": "user", "content": [{"text": user_message}]},
        {"role": "assistant", "content": [{"text": reply}]},
    ]
    return reply, new_history[-MAX_HISTORY_MESSAGES:]


# --------------------------------------------------------------------------- #
# Handler (API Gateway proxy)
# --------------------------------------------------------------------------- #
def _response(status: int, body: dict) -> dict:
    return {"statusCode": status, "headers": CORS_HEADERS, "body": json.dumps(body, ensure_ascii=False)}


def lambda_handler(event, context):
    method = (event.get("httpMethod")
              or event.get("requestContext", {}).get("http", {}).get("method", "POST"))
    if method == "OPTIONS":
        return _response(200, {})

    try:
        body = event.get("body") or "{}"
        if event.get("isBase64Encoded"):
            import base64
            body = base64.b64decode(body).decode("utf-8")
        payload = json.loads(body) if isinstance(body, str) else body
    except (ValueError, TypeError):
        return _response(400, {"error": "El cuerpo debe ser JSON valido."})

    message = (payload.get("message") or "").strip()
    if not message:
        return _response(400, {"error": "Falta el campo 'message'."})
    if len(message) > 2000:
        return _response(400, {"error": "El mensaje es demasiado largo (max. 2000 caracteres)."})

    try:
        reply, history = chat(message, payload.get("history"))
        return _response(200, {"reply": reply, "history": history})
    except ClientError as e:
        err = e.response.get("Error", {})
        logger.exception("Error de AWS")
        return _response(502, {"error": f"Error de AWS: {err.get('Code')}"})
    except Exception:  # noqa: BLE001
        logger.exception("Error inesperado")
        return _response(500, {"error": "Error interno procesando la consulta."})
