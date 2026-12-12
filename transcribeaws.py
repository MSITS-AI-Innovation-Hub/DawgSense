import boto3, hashlib, re

transcribe = boto3.client("transcribe")
OUT_BUCKET = "YOUR-TRANSCRIPTS-BUCKET"   # a separate bucket, see the warning below

def start_transcription(bucket, key, version):
    # Job names: letters, numbers, . _ - only (max 200 chars), and must be unique
    digest = hashlib.sha256(f"{bucket}/{key}/{version}".encode()).hexdigest()[:16]
    safe = re.sub(r"[^0-9a-zA-Z._-]", "_", key.rsplit("/", 1)[-1])[:60]
    job_name = f"{safe}-{digest}"

    transcribe.start_transcription_job(
        TranscriptionJobName=job_name,
        LanguageCode="en-US",
        Media={"MediaFileUri": f"s3://{bucket}/{key}"},
        OutputBucketName=OUT_BUCKET,
        OutputKey=f"transcripts/{job_name}.json",
        Settings={
            "ShowSpeakerLabels": True,
            "MaxSpeakerLabels": 4,      # set to the expected number of speakers (2 to 10)
        },
    )
    return job_name