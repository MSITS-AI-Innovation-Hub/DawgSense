import json, boto3, urllib.parse

sfn = boto3.client("stepfunctions")
STATE_MACHINE_ARN = "arn:aws:states:...:stateMachine:ProcessingPipeline"

DOC_EXT = (".pdf", ".png", ".jpg", ".jpeg", ".tiff")
VIDEO_EXT = (".mp4", ".mov", ".avi", ".mkv", ".mp3", ".wav")

def handler(event, context):
    for record in event["Records"]:
        bucket = record["s3"]["bucket"]["name"]
        key = urllib.parse.unquote_plus(record["s3"]["object"]["key"])

        if key.lower().endswith(DOC_EXT):
            kind = "document"
        elif key.lower().endswith(VIDEO_EXT):
            kind = "video"
        else:
            continue

        sfn.start_execution(
            stateMachineArn=STATE_MACHINE_ARN,
            input=json.dumps({"bucket": bucket, "key": key, "type": kind}),
        )