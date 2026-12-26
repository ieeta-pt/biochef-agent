"""What a workflow lets leave the node: the outputs it wires to an output block.

The run's listing (node/runtime.py) and the approval page (ui/views.py) both read
it from here, so the page never says something leaves that the run would keep, or
the other way round. An output that only feeds the next step stays in the
workspace and goes with it.
"""


def leaving(workflow):
    """[{step, output, also_read_by}] for each step output wired to an output block,
    in the order of step and output. `also_read_by` names the steps that read it too.
    """
    if not isinstance(workflow, dict):
        return []
    kinds = {node.get("id"): node.get("type") for node in workflow.get("nodes") or []
             if isinstance(node, dict)}
    edges = [edge for edge in workflow.get("edges") or [] if isinstance(edge, dict)]
    found = {}
    for edge in edges:
        if (kinds.get(edge.get("source")) == "workflowNode"
                and kinds.get(edge.get("target")) == "outputWorkflowNode"):
            found[(edge["source"], edge.get("sourceHandle"))] = None
    rows = []
    for step, output in sorted(found, key=lambda key: (str(key[0]), str(key[1]))):
        readers = sorted({edge["target"] for edge in edges
                          if (edge.get("source"), edge.get("sourceHandle")) == (step, output)
                          and kinds.get(edge.get("target")) == "workflowNode"})
        rows.append({"step": step, "output": output, "also_read_by": readers})
    return rows
