# Commissioning devices

Adding a converter and its field devices, and approving a device profile for a new model.

## 1. Find converters on the device network

```bash
telemetry-agent discover network 192.168.50.0/24
telemetry-agent discover network 192.168.50.0/24 --report   # also report them to the backend as "discovered"
```

Each host with the Modbus port open is listed with its MAC from the ARP table. Only hosts on the gateway's own
network have one; others are listed but not reported (an IP address is not a stable identity). To scan
automatically, set `discovery_networks` (see [configuration](configuration.md)).

## 2. Find the field devices behind a converter

```bash
telemetry-agent discover units --host 192.168.50.21 --units 1-16
```

Any reply counts, including Modbus exceptions such as "illegal data address": a device answers at that
address. Each silent address costs a full timeout, so scan a small range. Staff can also ask the gateway to scan
a device from the backend; the agent answers with the unit IDs that reply.

## 3. Bench-test a device profile

Write the draft profile from the vendor's register table (see
[examples/profiles/es35_sw.json](../examples/profiles/es35_sw.json)) and compare with the device's display or a
reference instrument:

```bash
telemetry-agent bench --host 192.168.50.21 --unit 2 --profile es35_sw.json \
    --expect temperature_c=24.1 --expect humidity_percent=55 --output es35_sw-bench.json
```

The output shows raw register words, the decoded value, and the usual mistakes side by side (other word order,
other signedness, unscaled), with PASS/FAIL against `--expect` within `--tolerance` percent. The JSON record is
the evidence to attach when approving the profile.

## 4. Configure on the backend

Approve the profile, claim the discovered converter, add channels from the profile at each unit ID, and choose
what each channel measures. The gateway picks up the change within `config_refresh_s`.
