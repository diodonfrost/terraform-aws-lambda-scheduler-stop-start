"""Tests for the instance running waiter."""

import logging
from unittest.mock import patch

import boto3
import pytest
from botocore.exceptions import ClientError, WaiterError
from moto import mock_aws

from package.scheduler.autoscaling_handler import AutoscalingScheduler
from package.scheduler.waiters import AwsWaiters

from .utils import launch_ec2_instances

REGION = "eu-west-1"


def test_waiter_settings_default(monkeypatch):
    """Waiter keeps the historical 15 x 15 seconds settings by default."""
    monkeypatch.delenv("INSTANCE_WAITER_DELAY", raising=False)
    monkeypatch.delenv("INSTANCE_WAITER_MAX_ATTEMPTS", raising=False)
    waiter = AwsWaiters(region_name=REGION)
    assert (waiter.delay, waiter.max_attempts) == (15, 15)


@pytest.mark.parametrize(
    "delay, max_attempts, expected",
    [
        ("5", "40", (5, 40)),
        ("0", "-1", (15, 15)),
        ("abc", "", (15, 15)),
    ],
)
def test_waiter_settings_from_env(monkeypatch, delay, max_attempts, expected):
    """Waiter reads its settings from the lambda environment."""
    monkeypatch.setenv("INSTANCE_WAITER_DELAY", delay)
    monkeypatch.setenv("INSTANCE_WAITER_MAX_ATTEMPTS", max_attempts)
    waiter = AwsWaiters(region_name=REGION)
    assert (waiter.delay, waiter.max_attempts) == expected


@mock_aws
def test_waiter_passes_settings_to_boto():
    """Configured settings are given to the boto3 waiter."""
    instance_id = launch_ec2_instances(1, REGION, "tostop", "true")["Instances"][0][
        "InstanceId"
    ]
    waiter = AwsWaiters(region_name=REGION, delay=3, max_attempts=7)
    with patch("botocore.waiter.Waiter.wait") as wait:
        assert waiter.instance_running([instance_id]) is True
    wait.assert_called_once()
    assert wait.call_args.kwargs == {
        "InstanceIds": [instance_id],
        "WaiterConfig": {"Delay": 3, "MaxAttempts": 7},
    }


@mock_aws
def test_waiter_timeout_logs_instances_not_running(caplog):
    """A waiter timeout is logged with the stuck instances instead of raising."""
    instance_id = launch_ec2_instances(1, REGION, "tostop", "true")["Instances"][0][
        "InstanceId"
    ]
    boto3.client("ec2", region_name=REGION).stop_instances(InstanceIds=[instance_id])
    waiter = AwsWaiters(region_name=REGION, delay=1, max_attempts=1)
    error = WaiterError(
        name="InstanceRunning", reason="Max attempts exceeded", last_response={}
    )
    with (
        patch("botocore.waiter.Waiter.wait", side_effect=error),
        caplog.at_level(logging.ERROR),
    ):
        assert waiter.instance_running([instance_id]) is False
    assert f"{instance_id} (stopped)" in caplog.text
    assert "Max attempts exceeded" in caplog.text


@mock_aws
def test_waiter_client_error_is_logged(caplog):
    """An API error during the wait is logged with the instance ids."""
    waiter = AwsWaiters(region_name=REGION)
    error = ClientError(
        {"Error": {"Code": "UnauthorizedOperation", "Message": "denied"}},
        "DescribeInstances",
    )
    with (
        patch("botocore.waiter.Waiter.wait", side_effect=error),
        caplog.at_level(logging.ERROR),
    ):
        assert waiter.instance_running(["i-0123456789abcdef0"]) is False
    assert "i-0123456789abcdef0" in caplog.text


def test_waiter_without_instances():
    """Nothing is awaited when no instance was started."""
    assert AwsWaiters(region_name=REGION).instance_running([]) is True


@mock_aws
def test_autoscaling_start_resumes_groups_when_waiter_fails():
    """Auto Scaling groups are resumed even if the instances never get running."""
    asg = boto3.client("autoscaling", region_name=REGION)
    ec2 = boto3.client("ec2", region_name=REGION)
    template = ec2.create_launch_template(
        LaunchTemplateName="test-lt",
        LaunchTemplateData={"ImageId": "ami-02df9ea15c1778c9c"},
    )["LaunchTemplate"]
    asg.create_auto_scaling_group(
        AutoScalingGroupName="asg",
        LaunchTemplate={"LaunchTemplateId": template["LaunchTemplateId"]},
        MinSize=1,
        MaxSize=1,
        DesiredCapacity=1,
        AvailabilityZones=[f"{REGION}a"],
        Tags=[{"Key": "tostop", "Value": "true", "PropagateAtLaunch": True}],
    )
    scheduler = AutoscalingScheduler(region_name=REGION)
    tags = [{"Key": "tostop", "Values": ["true"]}]
    scheduler.stop(aws_tags=tags)

    error = WaiterError(
        name="InstanceRunning", reason="Max attempts exceeded", last_response={}
    )
    with patch("botocore.waiter.Waiter.wait", side_effect=error):
        scheduler.start(aws_tags=tags)

    group = asg.describe_auto_scaling_groups(AutoScalingGroupNames=["asg"])
    assert group["AutoScalingGroups"][0]["SuspendedProcesses"] == []
