from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace

import pytest
from studio_streaming import StreamCheckpoint, StreamPosition
from studio_streaming import kafka as kafka_adapter
from studio_streaming.kafka import (
    MAX_KAFKA_BATCH_BYTES,
    MAX_KAFKA_RECORD_BYTES,
    KafkaInputRejected,
    KafkaJsonSource,
)


@dataclass(frozen=True)
class _TopicPartition:
    topic: str
    partition: int
    offset: int


class _Message:
    def __init__(self, value: bytes, offset: int, partition: int = 0) -> None:
        self._value = value
        self._offset = offset
        self._partition = partition

    def error(self):
        return None

    def value(self):
        return self._value

    def key(self):
        return None

    def timestamp(self):
        return (0, 1_700_000_000_000)

    def partition(self):
        return self._partition

    def offset(self):
        return self._offset


class _Consumer:
    def __init__(self, messages: list[_Message]) -> None:
        self.messages = messages
        self.config = None
        self.assignments = None
        self.consume_args = None
        self.consume_calls = []
        self.closed = False

    def assign(self, assignments) -> None:
        self.assignments = assignments

    def consume(self, *, num_messages: int, timeout: float):
        call = (num_messages, timeout)
        self.consume_calls.append(call)
        if self.consume_args is None:
            self.consume_args = call
        messages, self.messages = self.messages[:num_messages], self.messages[num_messages:]
        return messages

    def close(self) -> None:
        self.closed = True


def _source(monkeypatch: pytest.MonkeyPatch, messages: list[_Message], *, config=None):
    consumer = _Consumer(messages)

    def consumer_type(settings):
        return _capture_config(consumer, settings)

    fake_kafka = SimpleNamespace(
        Consumer=consumer_type,
        TopicPartition=_TopicPartition,
        KafkaError=SimpleNamespace(_PARTITION_EOF=-191),
        OFFSET_BEGINNING=-2,
    )
    monkeypatch.setattr(kafka_adapter, "import_module", lambda _name: fake_kafka)
    source = KafkaJsonSource(
        bootstrap_servers="localhost:9092",
        topic="events",
        partitions=(0,),
        config=config,
    )
    return source, consumer


def _capture_config(consumer: _Consumer, settings: dict[str, object]) -> _Consumer:
    consumer.config = settings
    return consumer


def test_kafka_source_applies_ronin_owned_fetch_and_queue_budgets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source, consumer = _source(monkeypatch, [_Message(b'{"event":"ok"}', 0)])

    try:
        batch = source.poll(StreamCheckpoint(), limit=10, timeout_seconds=0.1)

        assert batch.records[0].value == {"event": "ok"}
        assert consumer.config["enable.auto.commit"] is False
        assert consumer.config["enable.auto.offset.store"] is False
        assert consumer.config["max.partition.fetch.bytes"] == MAX_KAFKA_RECORD_BYTES + 512
        assert consumer.config["fetch.max.bytes"] == MAX_KAFKA_BATCH_BYTES
        assert consumer.config["receive.message.max.bytes"] == MAX_KAFKA_BATCH_BYTES + 512
        assert consumer.config["queued.max.messages.kbytes"] * 1024 >= MAX_KAFKA_BATCH_BYTES
        assert consumer.assignments == [_TopicPartition("events", 0, -2)]
        assert consumer.consume_args == (10, 0.1)
    finally:
        source.close()

    assert consumer.closed


def test_kafka_source_surfaces_broker_metadata_failure_before_idle_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _UnavailableConsumer(_Consumer):
        def list_topics(self, *, topic: str, timeout: float):
            assert topic == "events"
            assert timeout == 0.1
            raise RuntimeError("broker unavailable")

    consumer = _UnavailableConsumer([])

    def consumer_type(settings):
        return _capture_config(consumer, settings)

    fake_kafka = SimpleNamespace(
        Consumer=consumer_type,
        TopicPartition=_TopicPartition,
        KafkaError=SimpleNamespace(_PARTITION_EOF=-191),
        OFFSET_BEGINNING=-2,
    )
    monkeypatch.setattr(kafka_adapter, "import_module", lambda _name: fake_kafka)
    source = KafkaJsonSource(
        bootstrap_servers="localhost:9092",
        topic="events",
        partitions=(0,),
    )

    try:
        with pytest.raises(RuntimeError, match="broker unavailable"):
            source.poll(StreamCheckpoint(), limit=1, timeout_seconds=0.0)
    finally:
        source.close()

    assert consumer.closed


def test_kafka_source_reprobes_metadata_for_each_consumer_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    consumers: list[_Consumer] = []

    class _MetadataConsumer(_Consumer):
        def __init__(self) -> None:
            super().__init__([_Message(b'{"event":"ok"}', 0)])
            self.metadata_calls = 0

        def list_topics(self, *, topic: str, timeout: float):
            assert topic == "events"
            del timeout
            self.metadata_calls += 1

    def consumer_type(settings):
        consumer = _MetadataConsumer()
        consumers.append(_capture_config(consumer, settings))
        return consumer

    fake_kafka = SimpleNamespace(
        Consumer=consumer_type,
        TopicPartition=_TopicPartition,
        KafkaError=SimpleNamespace(_PARTITION_EOF=-191),
        OFFSET_BEGINNING=-2,
    )
    monkeypatch.setattr(kafka_adapter, "import_module", lambda _name: fake_kafka)
    first = KafkaJsonSource(
        bootstrap_servers="cache-test:9092",
        topic="events",
        partitions=(0,),
    )
    second = KafkaJsonSource(
        bootstrap_servers="cache-test:9092",
        topic="events",
        partitions=(0,),
    )

    try:
        first.poll(StreamCheckpoint(), limit=1, timeout_seconds=0.0)
        second.poll(StreamCheckpoint(), limit=1, timeout_seconds=0.0)
    finally:
        first.close()
        second.close()

    assert [consumer.metadata_calls for consumer in consumers] == [1, 1]


def test_kafka_source_surfaces_missing_partition_leader_before_idle_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _UnavailablePartitionConsumer(_Consumer):
        def list_topics(self, *, topic: str, timeout: float):
            assert topic == "events"
            assert timeout == 0.1
            return SimpleNamespace(
                topics={
                    "events": SimpleNamespace(
                        partitions={0: SimpleNamespace(error=None, leader=-1)}
                    )
                }
            )

    consumer = _UnavailablePartitionConsumer([])

    def consumer_type(settings):
        return _capture_config(consumer, settings)

    fake_kafka = SimpleNamespace(
        Consumer=consumer_type,
        TopicPartition=_TopicPartition,
        KafkaError=SimpleNamespace(_PARTITION_EOF=-191),
        OFFSET_BEGINNING=-2,
    )
    monkeypatch.setattr(kafka_adapter, "import_module", lambda _name: fake_kafka)
    source = KafkaJsonSource(
        bootstrap_servers="localhost:9092",
        topic="events",
        partitions=(0,),
    )

    try:
        with pytest.raises(RuntimeError, match="partition metadata unavailable"):
            source.poll(StreamCheckpoint(), limit=1, timeout_seconds=0.0)
    finally:
        source.close()

    assert consumer.closed


def test_kafka_source_surfaces_partition_watermark_failure_before_idle_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _UnavailableWatermarkConsumer(_Consumer):
        def list_topics(self, *, topic: str, timeout: float):
            assert topic == "events"
            assert timeout == 0.1
            return SimpleNamespace(
                topics={
                    "events": SimpleNamespace(partitions={0: SimpleNamespace(error=None, leader=1)})
                }
            )

        def get_watermark_offsets(self, topic_partition, *, timeout: float, cached: bool):
            assert topic_partition == _TopicPartition("events", 0, -2)
            assert timeout == 0.1
            assert cached is False
            raise RuntimeError("broker watermark unavailable")

    consumer = _UnavailableWatermarkConsumer([])

    def consumer_type(settings):
        return _capture_config(consumer, settings)

    fake_kafka = SimpleNamespace(
        Consumer=consumer_type,
        TopicPartition=_TopicPartition,
        KafkaError=SimpleNamespace(_PARTITION_EOF=-191),
        OFFSET_BEGINNING=-2,
    )
    monkeypatch.setattr(kafka_adapter, "import_module", lambda _name: fake_kafka)
    source = KafkaJsonSource(
        bootstrap_servers="localhost:9092",
        topic="events",
        partitions=(0,),
    )

    try:
        with pytest.raises(RuntimeError, match="partition watermarks unavailable"):
            source.poll(StreamCheckpoint(), limit=1, timeout_seconds=0.0)
    finally:
        source.close()

    assert consumer.closed


def test_kafka_source_retries_a_transient_empty_poll_for_a_later_partition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _TransientEmptyConsumer(_Consumer):
        def __init__(self) -> None:
            super().__init__([])
            self.responses = [
                [],
                [
                    _Message(b'{"event":"partition-1-a"}', 0, partition=1),
                    _Message(b'{"event":"partition-1-b"}', 1, partition=1),
                ],
            ]

        def consume(self, *, num_messages: int, timeout: float):
            call = (num_messages, timeout)
            self.consume_calls.append(call)
            if self.consume_args is None:
                self.consume_args = call
            response, self.responses = self.responses[0], self.responses[1:]
            return response[:num_messages]

    consumer = _TransientEmptyConsumer()

    def consumer_type(settings):
        return _capture_config(consumer, settings)

    fake_kafka = SimpleNamespace(
        Consumer=consumer_type,
        TopicPartition=_TopicPartition,
        KafkaError=SimpleNamespace(_PARTITION_EOF=-191),
        OFFSET_BEGINNING=-2,
    )
    monkeypatch.setattr(kafka_adapter, "import_module", lambda _name: fake_kafka)
    source = KafkaJsonSource(
        bootstrap_servers="localhost:9092",
        topic="events",
        partitions=(0, 1),
    )

    try:
        batch = source.poll(
            StreamCheckpoint((StreamPosition(0, 31),)),
            limit=2,
            timeout_seconds=0.1,
        )

        assert [record.partition for record in batch.records] == [1, 1]
        assert batch.checkpoint.offset_for(0) == 31
        assert batch.checkpoint.offset_for(1) == 1
        assert len(consumer.consume_calls) == 2
    finally:
        source.close()

    assert consumer.closed


def test_kafka_source_uses_one_grace_poll_after_partial_deadline_fetch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _PartialConsumer(_Consumer):
        def __init__(self) -> None:
            super().__init__([])
            self.responses = [
                [
                    _Message(b'{"event":"partition-0-a"}', 0, partition=0),
                    _Message(b'{"event":"partition-1-a"}', 0, partition=1),
                ],
                [
                    _Message(b'{"event":"partition-0-b"}', 1, partition=0),
                    _Message(b'{"event":"partition-1-b"}', 1, partition=1),
                ],
            ]

        def consume(self, *, num_messages: int, timeout: float):
            call = (num_messages, timeout)
            self.consume_calls.append(call)
            if self.consume_args is None:
                self.consume_args = call
            response, self.responses = self.responses[0], self.responses[1:]
            return response[:num_messages]

    consumer = _PartialConsumer()

    def consumer_type(settings):
        return _capture_config(consumer, settings)

    fake_kafka = SimpleNamespace(
        Consumer=consumer_type,
        TopicPartition=_TopicPartition,
        KafkaError=SimpleNamespace(_PARTITION_EOF=-191),
        OFFSET_BEGINNING=-2,
    )
    monkeypatch.setattr(kafka_adapter, "import_module", lambda _name: fake_kafka)
    clock = iter((0.0, 0.2))
    monkeypatch.setattr(kafka_adapter.time, "monotonic", lambda: next(clock))
    source = KafkaJsonSource(
        bootstrap_servers="localhost:9092",
        topic="events",
        partitions=(0, 1),
    )

    try:
        batch = source.poll(StreamCheckpoint(), limit=4, timeout_seconds=0.1)
        assert len(batch.records) == 4
        assert len(consumer.consume_calls) == 2
        assert consumer.consume_calls[1][1] == kafka_adapter._KAFKA_PARTIAL_BATCH_GRACE_SECONDS
    finally:
        source.close()

    assert consumer.closed


def test_kafka_source_uses_one_grace_poll_after_empty_deadline_fetch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _RecoveredConsumer(_Consumer):
        def __init__(self) -> None:
            super().__init__([])
            self.responses = [
                [],
                [_Message(b'{"event":"after-restart"}', 0, partition=1)],
            ]

        def consume(self, *, num_messages: int, timeout: float):
            call = (num_messages, timeout)
            self.consume_calls.append(call)
            if self.consume_args is None:
                self.consume_args = call
            response, self.responses = self.responses[0], self.responses[1:]
            return response[:num_messages]

    consumer = _RecoveredConsumer()

    def consumer_type(settings):
        return _capture_config(consumer, settings)

    fake_kafka = SimpleNamespace(
        Consumer=consumer_type,
        TopicPartition=_TopicPartition,
        KafkaError=SimpleNamespace(_PARTITION_EOF=-191),
        OFFSET_BEGINNING=-2,
    )
    monkeypatch.setattr(kafka_adapter, "import_module", lambda _name: fake_kafka)
    clock = iter((0.0, 1.1))
    monkeypatch.setattr(kafka_adapter.time, "monotonic", lambda: next(clock))
    source = KafkaJsonSource(
        bootstrap_servers="localhost:9092",
        topic="events",
        partitions=(0, 1),
    )

    try:
        batch = source.poll(StreamCheckpoint(), limit=2, timeout_seconds=1.0)
        assert [record.partition for record in batch.records] == [1]
        assert len(consumer.consume_calls) == 2
        assert consumer.consume_calls[1][1] == kafka_adapter._KAFKA_EMPTY_BATCH_GRACE_SECONDS
    finally:
        source.close()

    assert consumer.closed


def test_kafka_source_reuses_consumer_until_source_is_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    consumers: list[_Consumer] = []

    def consumer_type(settings):
        consumer = _Consumer(
            [
                _Message(b'{"event":"partition-0"}', 0, partition=0),
                _Message(b'{"event":"partition-1"}', 0, partition=1),
            ]
        )
        consumers.append(_capture_config(consumer, settings))
        return consumer

    fake_kafka = SimpleNamespace(
        Consumer=consumer_type,
        TopicPartition=_TopicPartition,
        KafkaError=SimpleNamespace(_PARTITION_EOF=-191),
        OFFSET_BEGINNING=-2,
    )
    monkeypatch.setattr(kafka_adapter, "import_module", lambda _name: fake_kafka)
    source = KafkaJsonSource(
        bootstrap_servers="localhost:9092",
        topic="events",
        partitions=(0, 1),
    )

    try:
        first = source.poll(StreamCheckpoint(), limit=1, timeout_seconds=0.1)
        second = source.poll(first.checkpoint, limit=1, timeout_seconds=0.1)

        assert [record.partition for record in first.records] == [0]
        assert [record.partition for record in second.records] == [1]
        assert len(consumers) == 1
        assert not consumers[0].closed
    finally:
        source.close()

    assert consumers[0].closed


@pytest.mark.parametrize(
    "setting",
    [
        "fetch.max.bytes",
        "max.partition.fetch.bytes",
        "receive.message.max.bytes",
        "queued.max.messages.kbytes",
    ],
)
def test_kafka_connection_cannot_override_memory_budgets(setting: str) -> None:
    with pytest.raises(ValueError, match="must not override"):
        KafkaJsonSource(
            bootstrap_servers="localhost:9092",
            topic="events",
            partitions=(0,),
            config={setting: 128 * 1024 * 1024},
        )


def test_kafka_source_rejects_record_over_one_mib_before_decoding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source, consumer = _source(
        monkeypatch,
        [_Message(b" " * (MAX_KAFKA_RECORD_BYTES + 1), 0)],
    )

    try:
        with pytest.raises(ValueError, match="1 MiB record limit"):
            source.poll(StreamCheckpoint(), limit=10, timeout_seconds=0.0)
    finally:
        source.close()

    assert consumer.closed


@pytest.mark.parametrize(
    "raw",
    [b'{"event":1,"event":2}', b'{"event":NaN}'],
)
def test_kafka_source_rejects_ambiguous_json_values(
    monkeypatch: pytest.MonkeyPatch, raw: bytes
) -> None:
    source, consumer = _source(monkeypatch, [_Message(raw, 0)])

    try:
        with pytest.raises(KafkaInputRejected, match="valid UTF-8 JSON"):
            source.poll(StreamCheckpoint(), limit=1, timeout_seconds=0.0)
    finally:
        source.close()

    assert consumer.closed


@pytest.mark.parametrize("raw", [b"{invalid-json", b"[]", b"\xff"])
def test_kafka_source_rejects_poison_values(raw: bytes, monkeypatch: pytest.MonkeyPatch) -> None:
    source, consumer = _source(monkeypatch, [_Message(raw, 0)])

    try:
        with pytest.raises(KafkaInputRejected):
            source.poll(StreamCheckpoint(), limit=10, timeout_seconds=0.0)
    finally:
        source.close()

    assert consumer.closed


def test_kafka_source_rejects_micro_batch_over_eight_mib(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    value = '{"v":"' + ("a" * (MAX_KAFKA_RECORD_BYTES - 8)) + '"}'
    raw = value.encode("utf-8")
    assert len(raw) == MAX_KAFKA_RECORD_BYTES
    messages = [_Message(raw, offset) for offset in range(8)]
    messages.append(_Message(b" ", 8))
    source, consumer = _source(monkeypatch, messages)

    try:
        with pytest.raises(ValueError, match="8 MiB byte limit"):
            source.poll(StreamCheckpoint(), limit=10, timeout_seconds=0.0)
    finally:
        source.close()

    assert consumer.closed
