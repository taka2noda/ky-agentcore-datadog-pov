import json
import logging
import os

import boto3

from services.agent_service import invoke_agent

logger = logging.getLogger()
logger.setLevel(logging.INFO)

AWS_REGION = os.environ.get("AWS_REGION", "us-west-2")
AGENT_JOB_TABLE = os.environ.get("AGENT_JOB_TABLE", "")

_dynamodb = None


def _table():
    global _dynamodb
    if _dynamodb is None:
        _dynamodb = boto3.resource("dynamodb", region_name=AWS_REGION)
    return _dynamodb.Table(AGENT_JOB_TABLE)


def _update_status(job_id, status, **fields):
    expr = "SET #status = :status"
    values = {":status": status}
    names = {"#status": "status"}
    for key, value in fields.items():
        expr += f", #{key} = :{key}"
        values[f":{key}"] = value
        names[f"#{key}"] = key
    _table().update_item(
        Key={"job_id": job_id},
        UpdateExpression=expr,
        ExpressionAttributeNames=names,
        ExpressionAttributeValues=values
    )


def process_job(job):
    job_id = job["job_id"]
    actor_id = job["actor_id"]
    session_id = job["session_id"]
    message = job["message"]

    _update_status(job_id, "RUNNING")

    try:
        response_text = invoke_agent(message, session_id, actor_id)
        _update_status(job_id, "COMPLETED", response=response_text)
    except Exception as e:
        logger.error(f"Job {job_id} failed: {e}", exc_info=True)
        _update_status(job_id, "FAILED", error=str(e))
        raise


def lambda_handler(event, context):
    logger.info(f"Received event: {json.dumps(event)}")
    for record in event.get("Records", []):
        job = json.loads(record["body"])
        process_job(job)
