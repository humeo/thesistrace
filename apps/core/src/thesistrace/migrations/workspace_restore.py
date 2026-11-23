"""Control a coordinated Workspace restore through the independent private R2 bucket."""

import argparse
import json
from uuid import uuid4

import boto3
from botocore.exceptions import ClientError

KEY = "maintenance/active.json"


def control(client, bucket, action, cycle_id=None):
    try:
        previous = client.get_object(Bucket=bucket, Key=KEY)
    except ClientError as error:
        if error.response["ResponseMetadata"]["HTTPStatusCode"] != 404:
            raise
        previous = None
    if previous:
        with previous["Body"] as source:
            state = json.load(source)
    else:
        state = {"phase": "open"}
    if action == "status":
        return state
    if action == "begin":
        if state["phase"] != "open":
            raise ValueError("Another recovery is active")
        next_state = {"id": str(uuid4()), "phase": "draining"}
    else:
        transitions = {"capture": ("draining", "capture"), "verify": ("paused", "verify"),
                       "open": ("verified", "open")}
        required, next_phase = transitions[action]
        if state.get("id") != cycle_id or state["phase"] != required:
            raise ValueError("Restore identifier or current phase differs")
        if action == "open":
            marker = client.get_object(Bucket=bucket, Key=f"cycles/{cycle_id}/verified.json")
            with marker["Body"] as source:
                if json.load(source) != state:
                    raise ValueError("The durable verification record differs")
        next_state = {"id": cycle_id, "phase": next_phase}
    condition = {"IfMatch": previous["ETag"]} if previous else {"IfNoneMatch": "*"}
    client.put_object(Bucket=bucket, Key=KEY, Body=json.dumps(next_state).encode(),
                      ContentType="application/json", **condition)
    return next_state


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("begin", "capture", "status", "verify", "open"))
    parser.add_argument("--id", help="The identifier returned by begin")
    parser.add_argument("--profile", required=True, help="R2 recovery operator profile")
    parser.add_argument("--bucket", required=True)
    args = parser.parse_args()
    client = boto3.Session(profile_name=args.profile).client("s3")
    print(json.dumps(control(client, args.bucket, args.action, args.id)))


if __name__ == "__main__":
    main()
