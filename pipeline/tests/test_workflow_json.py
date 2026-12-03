import json
import os

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
WORKFLOW = os.path.join(ROOT, "comfyui", "workflows", "portrait-post.json")
REQUIRED = os.path.join(ROOT, "comfyui", "workflows", "required-nodes.json")


def _load():
    with open(WORKFLOW) as handle:
        return json.load(handle)


def test_workflow_parses_and_has_one_save():
    workflow = _load()

    saves = [node for node in workflow.values() if node["class_type"] == "Save3D"]
    assert len(saves) == 1
    assert saves[0]["inputs"]["filename_prefix"] == "portrait"


def test_every_node_has_a_class_type_and_valid_links():
    workflow = _load()

    for node_id, node in workflow.items():
        assert node["class_type"]
        for value in node["inputs"].values():
            if isinstance(value, list) and value and isinstance(value[0], str):
                assert value[0] in workflow, f"{node_id} links to missing node {value[0]}"


def test_required_nodes_cover_the_workflow():
    workflow = _load()
    with open(REQUIRED) as handle:
        required = set(json.load(handle))

    used = {node["class_type"] for node in workflow.values()}
    assert used <= required


def test_no_generative_3d_node_is_present():
    workflow = _load()

    used = {node["class_type"] for node in workflow.values()}
    assert not any(name in used for name in ("Hunyuan3D_2_1", "TRELLIS", "TripoSR", "InstantMesh"))