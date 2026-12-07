# Changelog - Cloud Discovery Chatbot

Formato basado en [Keep a Changelog](https://keepachangelog.com/es-ES/1.1.0/).

## [0.1.0] - 2026-12-07
### Añadido
- Lambda `cloud-discovery-chatbot` con Bedrock Converse + tool use (`query_resources`, `count_resources`, `get_resource_config`).
- Aggregator organizacional de AWS Config en la cuenta Security (administradora delegada).
- Stack CloudFormation: S3 + CloudFront (OAC), HTTP API con JWT authorizer de Cognito, throttling.
- Front de chat con login PKCE contra Cognito federado con IAM Identity Center.
- Modelo configurable por `MODEL_ID` (PoC con Claude Haiku 5.5).
- Diagrama de arquitectura draw.io.

### Pendiente
- Nombres de cuenta, filtrado de campos sensibles, restricción por cuenta/usuario, IaC de la Lambda.
