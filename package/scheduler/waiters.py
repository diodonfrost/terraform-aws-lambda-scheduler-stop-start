"""Autoscaling instances scheduler."""

import logging
import os
from typing import List, Optional

import boto3
from botocore.exceptions import ClientError, WaiterError

from .exceptions import ec2_exception

logger = logging.getLogger(__name__)

DEFAULT_WAITER_DELAY = 15
DEFAULT_WAITER_MAX_ATTEMPTS = 15


def _int_from_env(name: str, default: int) -> int:
    """Read a strictly positive integer from the environment."""
    value = os.getenv(name)
    if not value:
        return default
    try:
        parsed = int(value)
    except ValueError:
        logger.warning("Invalid %s value %r, using %s", name, value, default)
        return default
    if parsed < 1:
        logger.warning("Invalid %s value %r, using %s", name, value, default)
        return default
    return parsed


class AwsWaiters:
    """Abstract aws waiter in a class."""

    def __init__(
        self,
        region_name: Optional[str] = None,
        delay: Optional[int] = None,
        max_attempts: Optional[int] = None,
    ) -> None:
        """Initialize aws waiter.

        :param str region_name:
            AWS region name. Uses default configuration if not specified.
        :param int delay:
            Seconds between two polls, defaults to INSTANCE_WAITER_DELAY.
        :param int max_attempts:
            Maximum number of polls, defaults to INSTANCE_WAITER_MAX_ATTEMPTS.
        """
        if region_name:
            self.ec2 = boto3.client("ec2", region_name=region_name)
        else:
            self.ec2 = boto3.client("ec2")
        self.delay = delay or _int_from_env(
            "INSTANCE_WAITER_DELAY", DEFAULT_WAITER_DELAY
        )
        self.max_attempts = max_attempts or _int_from_env(
            "INSTANCE_WAITER_MAX_ATTEMPTS", DEFAULT_WAITER_MAX_ATTEMPTS
        )

    def instance_running(self, instance_ids: List[str]) -> bool:
        """Aws waiter for instance running.

        Wait ec2 instances are in running state. A timeout or an API error
        is logged with the instances that are not running instead of
        interrupting the scheduler.

        :param list instance_ids:
            The instance IDs to wait.
        :return:
            True if all instances are running, False otherwise.
        """
        if not instance_ids:
            return True
        try:
            self.ec2.get_waiter("instance_running").wait(
                InstanceIds=instance_ids,
                WaiterConfig={"Delay": self.delay, "MaxAttempts": self.max_attempts},
            )
            return True
        except WaiterError as exc:
            logger.error(
                "Instances not running after %s attempts every %ss: %s. %s",
                self.max_attempts,
                self.delay,
                self._describe_not_running(instance_ids),
                exc,
            )
        except ClientError as exc:
            ec2_exception("waiter", ", ".join(instance_ids), exc)
        return False

    def _describe_not_running(self, instance_ids: List[str]) -> str:
        """Return a readable list of the instances that are not running."""
        try:
            reservations = self.ec2.describe_instances(InstanceIds=instance_ids)[
                "Reservations"
            ]
        except ClientError:
            return ", ".join(instance_ids)
        states = {
            instance["InstanceId"]: instance["State"]["Name"]
            for reservation in reservations
            for instance in reservation["Instances"]
        }
        not_running = [
            f"{instance_id} ({states.get(instance_id, 'unknown')})"
            for instance_id in instance_ids
            if states.get(instance_id) != "running"
        ]
        return ", ".join(not_running) or ", ".join(instance_ids)
