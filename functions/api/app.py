import json
import logging
import os
import time
import uuid

import boto3

logger = logging.getLogger()
logger.setLevel(logging.INFO)

AWS_REGION = os.environ.get("AWS_REGION", "us-west-2")
AGENT_JOB_TABLE = os.environ.get("AGENT_JOB_TABLE", "")
AGENT_JOB_QUEUE_URL = os.environ.get("AGENT_JOB_QUEUE_URL", "")
JOB_TTL_SECONDS = 24 * 60 * 60

CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Headers": "Content-Type,Authorization",
    "Access-Control-Allow-Methods": "GET,POST,OPTIONS"
}

_dynamodb = None
_sqs = None


def _table():
    global _dynamodb
    if _dynamodb is None:
        _dynamodb = boto3.resource("dynamodb", region_name=AWS_REGION)
    return _dynamodb.Table(AGENT_JOB_TABLE)


def _sqs_client():
    global _sqs
    if _sqs is None:
        _sqs = boto3.client("sqs", region_name=AWS_REGION)
    return _sqs


def _response(status_code, body):
    return {"statusCode": status_code, "headers": CORS_HEADERS, "body": json.dumps(body)}


def _actor_id(event):
    claims = event.get("requestContext", {}).get("authorizer", {}).get("claims", {})
    return claims.get("sub")


def submit_job(event):
    actor_id = _actor_id(event)
    if not actor_id:
        return _response(401, {"error": "Unauthorized - no user identity"})

    body = json.loads(event.get("body") or "{}")
    message = body.get("message", "")
    session_id = body.get("session_id") or f"session-{uuid.uuid4()}"

    if not message:
        return _response(400, {"error": "message is required"})

    job_id = str(uuid.uuid4())
    now = int(time.time())

    _table().put_item(Item={
        "job_id": job_id,
        "actor_id": actor_id,
        "session_id": session_id,
        "status": "QUEUED",
        "created_at": now,
        "expires_at": now + JOB_TTL_SECONDS
    })

    _sqs_client().send_message(
        QueueUrl=AGENT_JOB_QUEUE_URL,
        MessageBody=json.dumps({
            "job_id": job_id,
            "actor_id": actor_id,
            "session_id": session_id,
            "message": message
        })
    )

    return _response(202, {"job_id": job_id, "session_id": session_id, "status": "QUEUED"})


def get_job(event):
    actor_id = _actor_id(event)
    if not actor_id:
        return _response(401, {"error": "Unauthorized - no user identity"})

    job_id = (event.get("pathParameters") or {}).get("job_id")
    if not job_id:
        return _response(400, {"error": "job_id is required"})

    item = _table().get_item(Key={"job_id": job_id}).get("Item")
    if not item or item.get("actor_id") != actor_id:
        return _response(404, {"error": "job not found"})

    return _response(200, {
        "job_id": job_id,
        "session_id": item.get("session_id"),
        "status": item.get("status"),
        "response": item.get("response"),
        "error": item.get("error")
    })


def lambda_handler(event, context):
    logger.info(f"Received event: {json.dumps(event)}")
    try:
        if event.get("httpMethod") == "POST":
            return submit_job(event)
        return get_job(event)
    except Exception as e:
        logger.error(f"Error: {e}", exc_info=True)
        return _response(500, {"error": str(e)})
