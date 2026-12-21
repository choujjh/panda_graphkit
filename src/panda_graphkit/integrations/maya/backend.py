"""Maya backend for materializing GraphKit operations and connections."""

from collections.abc import Iterable
import re
from typing import Any
import maya.cmds as cmds
from ...utils import nested_to_dict
from ...graph.core import (
    FLOAT,
    MATRIX4,
    VECTOR2,
    VECTOR3,
    INT,
    Port,
    Node,
    ConstNode,
    BackendNode,
)
from ...graph import Backend, NodeMap, OperationMap, BackendNodeOptimization
from ...graph.operations import ADD, SUM, MULTIPLY, PRODUCT, VECTOR
from ...graph.signatures import NUVV_O_V_SIG

from ...maya import (
    create_node,
    wrap_node,
    Node as MNode,
    Attr as MAttr,
)
from . import constants


class MayaBackend(Backend):
    """Build GraphKit graphs as nodes and attribute connections in Maya."""

    _type_mapping = {
        "matrix": MATRIX4,
        "double3": VECTOR3,
        "float3": VECTOR3,
        "double2": VECTOR2,
        "double": FLOAT,
        "float": FLOAT,
        "doubleLinear": FLOAT,
        "doubleAngle": FLOAT,
        "long": INT,
    }
    _node_mapping = {
        getattr(constants, x).operation: getattr(constants, x)
        for x in constants.__all__
        if isinstance(getattr(constants, x), OperationMap)
    }
    optimize_operations = [
        BackendNodeOptimization(
            checked_ops=[ADD, SUM],
            operand=SUM,
            identity_value=0,
        ),
        BackendNodeOptimization(
            checked_ops=[MULTIPLY, PRODUCT],
            operand=PRODUCT.without_signatures(NUVV_O_V_SIG),
            identity_value=1,
        ),
    ]

    def __init__(self):
        super().__init__()
        self.supported_operations_map[PRODUCT.name] = PRODUCT.without_signatures(
            NUVV_O_V_SIG
        )

    def resolve_attribute_type(self, node, attributes):
        """Resolve the attribute type for a Maya node attribute chain.

        Args:
            node: Node object whose attribute is being inspected.
            attributes: Sequence of attribute identifiers along the access path.

        Returns:
            The matching `AttributeType` for the final attribute.
        """
        node = node.name
        filtered_attributes = []

        for attribute in attributes:
            if hasattr(attribute, "name"):
                filtered_attributes.append(attribute.name)
            if hasattr(attribute, "value"):
                filtered_attributes.append(attribute.value)

        if not cmds.objExists(node):
            raise RuntimeError(f"Node {node} does not exist")
        attr = wrap_node(node)
        try:
            for attribute in filtered_attributes:
                attr = attr[attribute]
        except KeyError as e:
            raise RuntimeError(
                f"attribte {node}.{'.'.join(filtered_attributes)} not found"
            )
        attr_type = attr.type_
        if attr_type not in self._type_mapping:
            raise TypeError(f"Unsupported type {attr_type} for expression")
        return self._type_mapping[attr_type]

    def resolve_reference(self, value):
        if isinstance(value, MAttr):
            ret_list = [str(value.node)]
            ret_list.extend(
                part for part in re.split(r"[.\[\]]", value.attr_name) if part
            )
            return ret_list
        if isinstance(value, MNode):
            return [str(value)]
        return value

    def _create_nodes(self, graph):
        """Create Maya nodes for each backend-capable graph node.

        Args:
            graph: Graph to materialize into Maya dependencies.

        Returns:
            Mapping of node names to the created Maya node and its node map.
        """
        node_dict = {}
        available_node_types = set(cmds.allNodeTypes())
        for node in graph.get_nodes():
            if isinstance(node, ConstNode):
                continue
            if node.operation == VECTOR:
                # Vector constructors are wired component by component below.
                continue
            if isinstance(node, BackendNode):
                node_dict[node.name] = {"node": wrap_node(node.name), "map": None}
                continue
            if node.operation in self._node_mapping:
                maya_sig_map = self._node_mapping[node.operation].sig_map()
                node_sig = node.get_operation_signature()
                if node_sig not in maya_sig_map:
                    raise RuntimeError(
                        f"node signature not found for {node_sig} for operation {node.operation.name}"
                    )
                maya_ops = maya_sig_map[node_sig]
                for node_map in maya_ops:
                    if node_map.mapped_node_type not in available_node_types:
                        continue
                    maya_node = create_node(
                        node_map.mapped_node_type, node.name, **node_map.node_init
                    )
                    if maya_node.type_ == "unknown":
                        cmds.delete(str(maya_node))
                        continue
                    node_dict[node.name] = {"node": maya_node, "map": node_map}
                    break
                else:
                    raise RuntimeError(
                        f"No available Maya node for operation {node.operation.name}"
                    )
            else:
                raise KeyError(f"node {node} not created")

        return node_dict

    def _create_connections(self, graph, node_dict):
        """Connect the generated Maya nodes according to the graph topology."""
        for connection in graph.connections.values():
            # Getting source and attribute
            attr_list = []
            skip_connection = False
            for port_index, port in enumerate(
                [connection.source, connection.destination]
            ):
                port_map = maya_node = node_map = None
                # If node mapping does exist
                if port.node.name in node_dict:
                    port_map = node_dict[port.node.name]
                    maya_node = port_map["node"]
                    node_map = port_map["map"]
                # If no node mapping exists
                elif not isinstance(port.node, (BackendNode, ConstNode)):
                    if port_index == 1:
                        skip_connection = True
                        continue
                    else:
                        source_attr_list = []
                        for src_port in graph.input_src_ports(port.node):
                            if src_port.node.name in node_dict:
                                port_map = node_dict[src_port.node.name]
                                maya_node = port_map["node"]
                                node_map = port_map["map"]
                            source_attr_list.append(
                                self._get_attr(src_port, maya_node, node_map)
                            )
                        attr_list.append(source_attr_list)
                        continue
                attr_list.append(self._get_attr(port, maya_node, node_map))

            if skip_connection:
                continue
            source_attr = attr_list[0]
            dest_attr = attr_list[1]

            # One vector input can map to independent scalar matrix cells.
            if isinstance(dest_attr, list):
                components = list(source_attr)
                for index, dest_component in enumerate(dest_attr):
                    value = components[index] if index < len(components) else 0.0
                    dest_component.set_connect(value)
                continue

            # Connectin source and attribute
            # if source_attr returns a list
            if not isinstance(source_attr, MAttr) and isinstance(source_attr, list):
                src_dict = nested_to_dict(source_attr)
                for key, value in src_dict.items():
                    dest_chld_attr = dest_attr
                    for index in key:
                        dest_chld_attr = dest_chld_attr[index]

                    dest_chld_attr.set_connect(value)

            # if dest has children and source attr does not
            elif dest_attr.has_children() and (
                not isinstance(source_attr, Iterable)
                or (isinstance(source_attr, MAttr) and not source_attr.has_children())
            ):
                for dest_chld_attr in dest_attr:
                    dest_chld_attr.set_connect(source_attr)

            # if both have children
            elif (isinstance(source_attr, MAttr) and source_attr.has_children()) and (
                dest_attr.has_children()
            ):
                source_len = len(source_attr)
                dest_len = len(dest_attr)
                if source_len == dest_len:
                    dest_attr.set_connect(source_attr)
                else:
                    min_len = min(source_len, dest_len)
                    source_list = [x for x in source_attr][:min_len]
                    dest_list = [x for x in dest_attr][:min_len]

                    for source_chld_attr, dest_chld_attr in zip(source_list, dest_list):
                        dest_chld_attr.set_connect(source_chld_attr)

            else:
                dest_attr.set_connect(source_attr)

    def _map_variables(self, variables: dict[str, Any], node_dict: dict[Node:Any]):
        """Maps backend to variables

        Args:
            graph: Graph containing the connections to materialize.
            node_dict: Backend node data returned by :meth:`_create_nodes`.
        """
        ret_variables = {}
        for key, value in variables.items():
            if value.node.name not in node_dict:
                ret_variables[key] = None
                continue
            port_map = node_dict[value.node.name]
            ret_variables[key] = self._get_attr(
                value, port_map["node"], port_map["map"]
            )

        return ret_variables

    def _get_attr(
        self, port: Port, maya_node: MNode, node_map: NodeMap
    ) -> MAttr | list[MAttr]:
        """Gets attribute from mapped maya node

        Args:
            port (Port):
            maya_node (MNode):
            node_map (NodeMap):

        Returns:
            MAttr:
        """
        node = port.node

        if isinstance(node, ConstNode):
            return node.value
        if isinstance(node, BackendNode):
            attrs = port.attribute_list
        else:
            attrs = node_map.get_backend_attr_name(port)
        if len(attrs) == 1 and isinstance(attrs[0], tuple):
            return [maya_node[name] for name in attrs[0]]
        curr_attr = maya_node
        for attr in attrs:
            curr_attr = curr_attr[attr]
        return curr_attr
