# Limitations

This repository contains code and supporting materials developed as part of a Mississippi Artificial Intelligence Innovation Hub Proof of Concept project. The contents are provided for prototype demonstration purposes. They are not production ready by default and may include simplified workflows, incomplete security guardrails, placeholder integrations, or reduced controls appropriate only for a Proof-of-Concept environment.

TruStory output is advisory. It needs human investigator review. It is not a credibility or legal determination.

## Analysis limits

### Results depend on speaker labels

The analysis skips interviewer turns before claim extraction (`SKIP_SPEAKERS` in `Bedrockfunction.py`). The interviewer is guessed as the diarized speaker with the highest share of questions, unless a reviewer relabels the speakers. If Amazon Transcribe assigns a witness answer to the interviewer, that answer never becomes a claim and is never compared.

This happened on synthetic showcase case 3. Transcribe labeled the witness's answers as the interviewer on one statement. Designed contradictions that depended on those answers were not found.

Mitigation in the PoC: a reviewer can correct speaker labels in the transcript view, and the analysis applies the corrections when it runs again. Every flag shows the diarized speaker label so it can be checked.

### Interviewer speech can be attributed to the person interviewed

After case 3 was re-rendered with a 1.0 second pause between each question and answer, the witness's answers stayed on the witness speaker. But two short interviewer questions were still merged onto the witness speaker. Interviewer speech can therefore end up in the claims of the person interviewed.

### Consistent pair labeling is optional and unevaluated

Consistent pair labeling is implemented behind the `TRUSTORY_KEEP_CONSISTENT` flag (off by default). It has not been evaluated against the live model because sandbox access ended; evaluation steps are in [testing.md](testing.md).

With the flag off (default), the comparison asks only for possible conflicts and the verification step drops pairs that are consistent or compatible, matching the evaluated pipeline. One exception: when a statement still has a generic speaker label, a dropped pair is kept as "needs review".

With the flag on, verification can keep same-subject, same-category pairs labeled consistent (capped per case). The UI and report can show those items, including an illustrative demo fixture section. Do not treat demo consistent items as measured model output.

### False positive flags

On synthetic showcase cases 2 and 4, some flags were labeled possible contradiction where the gold set marks the pair as consistent. Examples: two statements gave different arrival times for what the model treated as the same event, and statements named different people present at a location. A human must check each flag against the excerpts.

### Other analysis limits

- The evaluation set is small: 4 cases and 32 labeled pairs, written by one labeler. Treat every number as a rough indicator.
- All evaluation audio is synthetic text-to-speech. Results will not transfer to real interrogation recordings.
- The published comparison metrics were measured on gold transcripts with the `extract-v2` prompt. The current code uses `extract-v3`.
- The accented audio condition was not tested in the comparison run.
- A small first check on real audio was done and is not a validation.
- The model is not fine-tuned. It is Claude Haiku 4.5 on Amazon Bedrock, called with prompts.

## System limits

- The default auth mode is one shared API key. Every caller with the key can use every endpoint. Cognito with roles is available with `-c authMode=cognito`. See [security-notes.md](security-notes.md).
- Analysis runs in one Lambda function with a 15 minute limit and a cap of 60 Bedrock calls per case. Large cases would need a different design.
- Single page PDFs use Textract sync. Multi page PDFs use Textract async. DOCX text is extracted with the Python standard library.
- Bedrock calls go to `us-east-1` regardless of the stack region.
- The CDK stack does not deploy or host the web app.
- In sandbox mode there is no malware scan and no customer managed KMS key. Scans are reported as not run, never as clean.
- GuardDuty detection and containment beyond upload scanning are not implemented.
- The two demo video clips are not included in this release. Demo mode uses the text statement and the demo fixtures.
- Cost was not measured end to end. Only a list-price estimate of Bedrock tokens exists for the synthetic evaluation runs.
