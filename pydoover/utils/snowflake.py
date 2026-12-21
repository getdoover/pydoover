import itertools
import random
import time

from datetime import datetime, timezone

# 00:00:00, Jan 1, 2025
DOOVER_EPOCH = 1735689600000

# Message IDs for times before LEGACY_BEFORE_MS (00:00:00, Jan 2, 2025) are
# LEGACY_BASE + (unix_ms << 5 | sequence): always 14 digits, and below every
# current-format ID.
LEGACY_BASE = 10**13
LEGACY_END = 10**14
LEGACY_BEFORE_MS = DOOVER_EPOCH + 86_400_000


class SnowflakeType:
    Unknown = 0
    Agent = 1
    Message = 2
    Channel = 3
    WSSSession = 4
    ProcessorSchedule = 5
    Token = 6
    NotificationEndpoint = 7
    NotificationSubscription = 8
    Attachment = 9
    Alarm = 10
    OneShotMessage = 11


nums = list(range(16))
random.shuffle(nums)
RANDOM_NUMBERS = itertools.cycle(nums)


def generate_snowflake_id(
    type_id: int = SnowflakeType.Unknown, region_id: int = 0, instance_id: int = 0
):
    millis = int(time.time() * 1000 - DOOVER_EPOCH)
    rand = next(RANDOM_NUMBERS)

    return millis << 22 | region_id << 18 | instance_id << 8 | type_id << 4 | rand


def generate_snowflake_id_at(
    at: datetime,
    type_id: int = SnowflakeType.Unknown,
    region_id: int = 0,
    instance_id: int = 0,
    use_rand: bool = False,
):
    unix_ms = max(int(at.timestamp() * 1000), 0)
    if unix_ms < LEGACY_BEFORE_MS:
        sequence = random.randrange(32) if use_rand else 0
        return LEGACY_BASE + (unix_ms << 5 | sequence)

    millis = unix_ms - DOOVER_EPOCH
    if use_rand:
        rand = next(RANDOM_NUMBERS)
    else:
        rand = 0

    return millis << 22 | region_id << 18 | instance_id << 8 | type_id << 4 | rand


def get_datetime_from_snowflake(snowflake_id: int) -> datetime:
    if LEGACY_BASE <= snowflake_id < LEGACY_END:
        millis = (snowflake_id - LEGACY_BASE) >> 5
    else:
        millis = (snowflake_id >> 22) + DOOVER_EPOCH
    return datetime.fromtimestamp(millis / 1000, tz=timezone.utc)
