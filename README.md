# OpenDDIL Sensor Ingestion Gateway

This repository contains the entry points for all physical sensors entering the OpenDDIL architecture.

## The CloudEvents Mandate
**Rule:** No raw telemetry is allowed on the `raw-sensor-stream` Redpanda topic. 

All ingestors (DDS, RabbitMQ, HTTP) MUST wrap their payloads in a CloudEvents Protobuf envelope defined in the centralized contracts. The Kafka Message Key MUST be the device ID.

**Example Protobuf Structure:**
```protobuf
message CloudEvent {
  string id = 1;
  string source = 2;
  string type = 3;
  string time = 4;
  string datacontenttype = 5; // "application/protobuf"
  google.protobuf.Any data = 6;
}
```

## Configuration Engine
The ingestion gateway is fully data-driven. Topics, broker URLs, and sensor mappings are defined dynamically in `config.yaml` and validated via Pydantic in `config.py`. Do not hardcode these values in the Python scripts.

## Running the Ingestors

* **RTI DDS Ingestor:** Run `python dds_ingestor.py --domain-id 0`. This listens to the DDS mesh and wraps the payloads for Redpanda using the Schema Registry.

## Nation stamping
`DIS_NATION_RULES` is a JSON object with `overrides` (entity id -> nation) and `rules` (first match wins, kind-1 entities only). A matched entity's records carry `stamped_nation` in their origin block; with no nation the key is omitted. An override value of the literal string `"exempt"` keeps that entity out of every rule: it is never stamped. It is a plain string rather than JSON null because Helm gives null a special meaning in values (it removes a key when merged over a chart default, and is handled inconsistently across `-f` files).

## Readiness

`/healthz/ready` on the metrics port answers 200 always, with the real state in the JSON body (`ready`, `gates_pod`, the entity counters) and in the `dis_sidecar_ready` gauge (0/1), which is the signal to alert on. By default it gates nothing, so a sidecar can never pull a co-located simulator out of its Services. Set `READY_GATES_POD=1` to restore the gate (503 when not ready) for a pod with no simulator behind a Service.

## Sources heard

The DIS sidecar counts who it hears. A source is the (site, application) pair of a PDU's key entity id, the same two fields `DIS_NON_ASSET_SOURCES` reads. It is counted after the site filter and before the non-asset, admit, deny and assignment rules, so a source one of those rules then drops is still counted. A PDU of a type the sidecar does not read, or one the site filter drops, is not counted.

| Metric | Labels | Reads |
|---|---|---|
| `dis_source_pdus_total` | `source`, `declared` | PDUs heard from this source |
| `dis_source_first_seen_timestamp_seconds` | `source` | when it was first heard |
| `dis_source_last_seen_timestamp_seconds` | `source` | when it was last heard |
| `dis_source_table_overflow_total` | `declared` | PDUs from a source the table had no room for |
| `dis_source_note_errors_total` | | PDUs whose source could not be counted |

`source` is `<site>:<application>`. The table holds 256 sources and never evicts one: a source that finds it full gets no row and is counted as overflow. Site and application are chosen by the sender, so a flood of made-up pairs fills the table and shows as overflow, and it cannot push an earlier source out. A full table stays full until the sidecar restarts.

`declared` is `yes` or `no` only when `DIS_ADMITTED_ENTITY_IDS` is set: a source is declared when an admitted id carries its pair, or `DIS_NON_ASSET_SOURCES` names it. With a deny list, assignment rules or no entity filter the sidecar has named no sources, so every series reads `not_declared`. That means nothing was compared. It is not a count of zero undeclared sources.

Counting decides nothing. No PDU is dropped, held or changed on what the table holds, and nothing new is published.
