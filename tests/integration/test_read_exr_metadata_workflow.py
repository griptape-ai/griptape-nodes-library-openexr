"""Exercise fixed EXR metadata connections through the real flow serializer."""

import json
from pathlib import Path
from shutil import copyfile
from types import SimpleNamespace
from unittest.mock import patch

from griptape_nodes.node_library.library_registry import LibraryRegistry, LibrarySchema
from griptape_nodes.retained_mode.events.base_events import ExecutionGriptapeNodeEvent
from griptape_nodes.retained_mode.events.connection_events import CreateConnectionRequest, CreateConnectionResultSuccess
from griptape_nodes.retained_mode.events.execution_events import (
    NodeStartProcessEvent,
    ParameterValueUpdateEvent,
    ResolveNodeRequest,
    ResolveNodeResultSuccess,
)
from griptape_nodes.retained_mode.events.flow_events import (
    CreateFlowRequest,
    CreateFlowResultSuccess,
    DeleteFlowRequest,
    DeleteFlowResultSuccess,
    DeserializeFlowFromCommandsRequest,
    DeserializeFlowFromCommandsResultSuccess,
    SerializeFlowToCommandsRequest,
    SerializeFlowToCommandsResultSuccess,
)
from griptape_nodes.retained_mode.events.node_events import CreateNodeRequest, CreateNodeResultSuccess
from griptape_nodes.retained_mode.events.parameter_events import (
    SetParameterValueRequest,
    SetParameterValueResultSuccess,
)
from griptape_nodes.retained_mode.griptape_nodes import GriptapeNodes

from griptape_nodes_openexr.exr.exr_io import scan_exr_header
from griptape_nodes_openexr.nodes.read_exr import ReadEXR
from griptape_nodes_openexr.nodes.save_exr import SaveEXR

ROOT = Path(__file__).parents[2]


def test_serialized_metadata_connections_reopen_without_the_source(tmp_path: Path) -> None:
    source = Path(copyfile(ROOT / "tests/data/nuke_metadata.exr", tmp_path / "source.exr"))
    schema = LibrarySchema.model_validate_json((ROOT / "griptape-nodes-library.json").read_text(encoding="utf-8"))
    previous = LibraryRegistry._libraries.copy()
    LibraryRegistry._libraries.pop(schema.name, None)
    library = LibraryRegistry.generate_new_library(library_data=schema)
    for node_class in (ReadEXR, SaveEXR):
        metadata = next(node.metadata for node in schema.nodes if node.class_name == node_class.__name__)
        error = library.register_new_node_type(node_class, metadata)
        assert error is None
    context = GriptapeNodes.ContextManager()
    context.push_workflow("exr_metadata_test")
    flows: set[str] = set()
    try:
        flow_name = "exr_metadata"
        created = GriptapeNodes.handle_request(CreateFlowRequest(parent_flow_name=None, flow_name=flow_name))
        assert isinstance(created, CreateFlowResultSuccess)
        flows.add(flow_name)
        for node_type, name in (("ReadEXR", "reader"), ("SaveEXR", "writer")):
            node_result = GriptapeNodes.handle_request(
                CreateNodeRequest(node_type=node_type, specific_library_name=schema.name, node_name=name)
            )
            assert isinstance(node_result, CreateNodeResultSuccess), node_result.result_details
        reader = GriptapeNodes.ObjectManager().get_object_by_name("reader")
        assert isinstance(reader, ReadEXR)
        with patch.object(
            reader.engine.event_manager, "put_event", wraps=reader.engine.event_manager.put_event
        ) as emit:
            path_set = GriptapeNodes.handle_request(
                SetParameterValueRequest(node_name="reader", parameter_name="path", value=str(source))
            )
        assert isinstance(path_set, SetParameterValueResultSuccess), path_set.result_details
        value_updates = [
            event.wrapped_event.payload
            for ((event,), _) in emit.call_args_list
            if isinstance(event, ExecutionGriptapeNodeEvent)
            and isinstance(event.wrapped_event.payload, ParameterValueUpdateEvent)
        ]
        assert any(
            update.parameter_name == "compression" and update.value == "ZIP_COMPRESSION" for update in value_updates
        )
        assert any(
            update.parameter_name == "custom_attributes" and json.loads(update.value)["nuke/version"] == "15.0v1"
            for update in value_updates
        )
        assert all(update.parameter_name != "image" for update in value_updates)
        assert not any(
            isinstance(event, ExecutionGriptapeNodeEvent)
            and isinstance(event.wrapped_event.payload, NodeStartProcessEvent)
            for ((event,), _) in emit.call_args_list
        )
        assert reader.parameter_output_values.get("image") is None
        for output, input_name in (
            ("owner", "metadata_owner"),
            ("custom_attributes", "metadata_custom"),
            ("image", "image_in"),
        ):
            connection = GriptapeNodes.handle_request(
                CreateConnectionRequest(
                    source_node_name="reader",
                    source_parameter_name=output,
                    target_node_name="writer",
                    target_parameter_name=input_name,
                )
            )
            assert isinstance(connection, CreateConnectionResultSuccess), connection.result_details
        serialized = GriptapeNodes.handle_request(SerializeFlowToCommandsRequest(flow_name=flow_name))
        assert isinstance(serialized, SerializeFlowToCommandsResultSuccess), serialized.result_details
        context.pop_flow()
        deleted = GriptapeNodes.handle_request(DeleteFlowRequest(flow_name=flow_name))
        assert isinstance(deleted, DeleteFlowResultSuccess)
        flows.remove(flow_name)
        source.unlink()

        with (
            patch("griptape_nodes_openexr.nodes.read_exr.read_header") as scan,
            patch("griptape_nodes_openexr.nodes.read_exr.read_header_async") as scan_async,
        ):
            reopened = GriptapeNodes.handle_request(
                DeserializeFlowFromCommandsRequest(serialized_flow_commands=serialized.serialized_flow_commands)
            )
            assert isinstance(reopened, DeserializeFlowFromCommandsResultSuccess), reopened.result_details
            flows.add(reopened.flow_name)
            scan.assert_not_called()
            scan_async.assert_not_called()

        reader = GriptapeNodes.ObjectManager().get_object_by_name(reopened.node_name_mappings.get("reader", "reader"))
        assert isinstance(reader, ReadEXR)
        assert reader.get_parameter_value("path") == str(source)
        connections = GriptapeNodes.FlowManager().get_connections().get_all_outgoing_connections(reader)
        assert {edge.source_parameter.name: edge.target_parameter.name for edge in connections} == {
            "owner": "metadata_owner",
            "custom_attributes": "metadata_custom",
            "image": "image_in",
        }

        copyfile(ROOT / "tests/data/nuke_metadata.exr", source)
        writer = GriptapeNodes.ObjectManager().get_object_by_name(reopened.node_name_mappings.get("writer", "writer"))
        assert isinstance(writer, SaveEXR)
        output_paths = {"reader": tmp_path / "read.png", "writer": tmp_path / "written.exr"}

        def destination_for(path: Path) -> SimpleNamespace:
            def write(content: bytes) -> SimpleNamespace:
                path.write_bytes(content)
                return SimpleNamespace(location=str(path))

            return SimpleNamespace(write_bytes=write)

        with (
            patch.object(reader._output_file, "build_file", return_value=destination_for(output_paths["reader"])),
            patch.object(writer._output_file, "build_file", return_value=destination_for(output_paths["writer"])),
        ):
            resolve = GriptapeNodes.handle_request(ResolveNodeRequest(node_name=writer.name))
        assert isinstance(resolve, ResolveNodeResultSuccess), resolve.result_details
        assert writer.parameter_output_values.get("was_successful") is True, writer.parameter_output_values.get(
            "result_details"
        )
        written_header = scan_exr_header(str(output_paths["writer"])).parts[0].header
        assert written_header.custom["nuke/version"] == "15.0v1"
        assert written_header.custom["nuke/node_hash"] == "abc123def456"
    finally:
        if context.has_current_flow():
            context.pop_flow()
        try:
            for name in flows:
                deleted = GriptapeNodes.handle_request(DeleteFlowRequest(flow_name=name))
                assert isinstance(deleted, DeleteFlowResultSuccess)
        finally:
            context.pop_workflow()
            LibraryRegistry._libraries.clear()
            LibraryRegistry._libraries.update(previous)
