"""Resolve host-side names once. Never copy the producer schedule into the IR."""

import re

from ir.cdfg import CDFG, Applied, Limit, Memory, Partition, Pipeline

from .light_hls_bridge import Reports


def attributes(line: str) -> dict[str, str]:
    return {k.lower(): v for k, v in re.findall(r"(\w+)\s*=\s*([\w.+-]+)", line)}


def annotate(graph: CDFG, reports: Reports, roots: dict[str, str]) -> None:
    sched = reports.schedule
    cfg = sched.get("pragma_configuration", {})
    objects = {m["name"]: m for m in reports.binding.get("memory_objects", [])}
    parts = {
        p["memory"]: p
        for p in cfg.get("array_partitions", [])
        if p.get("scope", graph.top_function) == graph.top_function
    }
    pipe, unroll = (dict(cfg.get(k, {})) for k in ("pipeline", "unroll"))
    directives = graph.pragmas
    for line in reports.config.splitlines():
        attrs = attributes(line)
        if (
            line.startswith("array_partition")
            and attrs.get("scope", graph.top_function) == graph.top_function
        ):
            parts.setdefault(
                attrs["variable"],
                dict(
                    kind=next((k for k in ("complete", "cyclic", "block") if k in line), "none"),
                    dimension=int(attrs.get("dim", 1)),
                    factor=int(attrs.get("factor", 0)),
                ),
            )
        if line.startswith("loop_pipeline"):
            pipe.setdefault(attrs["label"], int(attrs.get("ii", 1)))
        if line.startswith("loop_unroll"):
            unroll.setdefault(attrs["label"], int(attrs.get("factor", 0)))
    labels = {b.orig_label: b.id for b in graph.cfg.basic_blocks}

    def loop_id(label: str) -> str | None:
        for p in sched.get("pipelines", []):
            if p["loop"] == label:
                head = labels.get(p["ir_loop"].split("-", 1)[-1])
                for loop in graph.loops:
                    if loop.header_bb == head:
                        loop.trip_count_est = p.get("trip_count") or loop.trip_count_est
                        return loop.id
        n = re.search(r"_(\d+)$", label)
        i = int(n[1]) - 1 if n else 0
        return graph.loops[i].id if 0 <= i < len(graph.loops) else None

    for label, factor in unroll.items():
        directives.applied.append(Applied("loop_unroll", loop_id=loop_id(label), factor=factor))
    for label, ii in pipe.items():
        target = loop_id(label)
        if not target:
            raise ValueError(f"cannot resolve pipeline target {label}")
        directives.constraints.append(Pipeline("loop_pipeline", target, ii))

    ids = add_memories(graph, reports, roots, objects, parts)
    # The labelled source preserves pragmas that the host schedule omits.
    scope = reports.source
    marker = f"HI_FUNCTION_BODY_BEGIN {graph.top_function} "
    if marker in scope:
        scope = scope.split(marker, 1)[1].split("HI_FUNCTION_BODY_END", 1)[0]
    stack = []
    for line in scope.splitlines():
        if label := re.search(r"HI_LOOP_BODY_BEGIN (\w+)", line):
            stack.append(label[1])
        if "HI_LOOP_BODY_END" in line and stack:
            stack.pop()
        match = re.match(r"\s*#pragma\s+HLS\s+(\w+)(.*)$", line, re.I)
        if not match:
            continue
        kind, body = match[1].lower(), match[2]
        attrs = attributes(body)
        if kind == "interface":
            directives.applied.append(
                Applied("interface", ids.get(attrs.get("port")), mode=attrs.get("mode"))
            )
        elif kind in ("allocation", "latency", "resource_limit", "resource"):
            category = "latency" if kind == "latency" else "resource_limit"
            if attrs.get("variable") in ids:
                attrs["variable"] = ids[attrs["variable"]]
            directives.constraints.append(
                Limit(category, attrs, loop_id(stack[-1]) if stack else None)
            )
    resolve_addresses(graph, {r: ids[n] for r, n in roots.items()}, reports.binding, ids)


def add_memories(
    graph: CDFG, reports: Reports, roots: dict[str, str], objects: dict, parts: dict
) -> dict[str, str]:
    directives = graph.pragmas
    sched = reports.schedule
    names = list(dict.fromkeys([*objects, *roots.values(), *parts]))
    ids = {name: f"mem_{i}" for i, name in enumerate(names)}
    for name, key in ids.items():
        obj = objects.get(name, {})
        port = sched.get("memory_interface_configuration", {}).get(name, {})
        count = obj.get("ports", port.get("ports", 1))
        part = parts.get(name, {})
        kind = part.get("kind", obj.get("partition_kind", "none"))
        banks = (
            obj.get("banks")
            or part.get("factor")
            or sched.get("memory_depth_configuration", {}).get(name, 1)
        )
        if kind == "none":
            banks = 1
        partition = Partition(kind, part.get("dimension", 0), part.get("factor") or banks, banks)
        local = any(r.startswith("op_") and n == name for r, n in roots.items())
        storage = "local_ram" if local or obj.get("storage") == "local" else "arg_ram"
        if obj.get("storage") == "rom":
            storage = "rom"
        usage = obj.get("port_usage", [])
        reads = sum(bool(p["read"]) for p in usage) if usage else count
        writes = sum(bool(p["write"]) for p in usage) if usage else count
        graph.memories.append(Memory(key, key, storage, reads, writes, partition))
        if part:
            directives.applied.append(
                Applied(
                    "array_partition", key, factor=partition.factor, dim=partition.dim, mode=kind
                )
            )
    return ids


def resolve_addresses(
    graph: CDFG, roots: dict[str, str], binding: dict, ids: dict[str, str]
) -> None:
    # Strength reduction can turn GEP into ptrtoint -> cyclic PHI/add -> inttoptr.
    bases = {token: {mem} for token, mem in roots.items()}
    changed = True
    while changed:
        changed = False
        for op in graph.ops:
            if op.opcode not in {
                "phi",
                "add",
                "sub",
                "getelementptr",
                "ptrtoint",
                "inttoptr",
                "bitcast",
                "select",
                "addrspacecast",
            }:
                continue
            values = op.inputs[1:] if op.opcode == "select" else op.inputs
            new = set().union(*(bases.get(v, set()) for v in values))
            if new and new != bases.get(op.id):
                bases[op.id] = new
                changed = True
    accesses = [op for op in graph.ops if op.side_effect in {"load", "store"}]
    bindings = binding.get("memory_access_bindings", [])
    for i, op in enumerate(accesses):
        targets = bases.get(op.inputs[-1], set())
        if len(targets) != 1:
            continue
        op.mem_id = next(iter(targets))
        mem = next(m for m in graph.memories if m.id == op.mem_id)
        if mem.partition.banks == 1:
            op.bank_id = 0
        # TODO(phase2): Strengthen positional binding alignment with per-BB /
        # instruction-level matching so complex multi-bank partitioned kernels
        # retain exact bank_id for SDC memory-port constraints.
        elif len(bindings) == len(accesses):
            item = bindings[i]
            if (
                item["is_write"] == (op.opcode == "store")
                and item.get("bank_mapping_exact")
                and not item["bank_dynamic"]
                and ids.get(item["memory"]) == op.mem_id
            ):
                op.bank_id = item["bank"]
