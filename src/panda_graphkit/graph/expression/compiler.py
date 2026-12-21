"""Compile analyzed expression ASTs into optimized computation graphs."""

from . import ast
from ..core import (
    Graph,
    Node,
    ConstNode,
    BackendNode,
    Port,
    OutputPort,
    Operation,
    Signature,
    infer_return_type,
    match_signature,
)
from ..backend import base
from ..backend.base import BackendNodeOptimization
from ..operations import math as ops_math


class Compiler:
    """Build and optimize a graph from a semantically analyzed AST."""

    def __init__(self, backend: base.Backend):
        """Initialize a compiler using the given backend."""
        self.graph = Graph()
        self.variables = {}
        self.backend = backend

    def compile(self, ast_node: ast.ASTNode, prefix: str, name: str):
        """Compile an AST, optimize its graph, and normalize its names."""
        self.ast_to_graph(ast_node, prefix, name)
        self.optimize_graph(prefix, name)
        self.graph.clean_names()

    def bind_inputs(self, input_bindings: dict[str, ast.ASTNode], prefix: str):
        """Convert analyzed input AST nodes into graph output ports."""
        for name, input_ast in input_bindings.items():
            if not isinstance(
                input_ast, (ast.Literal, ast.AttributeAccess, ast.FunctionCall)
            ):
                continue
            if input_ast.type_ is None:
                continue
            self.variables[name] = self.ast_to_graph(input_ast, prefix, name)

    def ast_to_graph(self, ast_node: ast.ASTNode, prefix: str, name: str) -> Port:
        """Convert one AST node and its children into graph ports."""
        nice_name = f"{name}_" if name != "" else ""
        full_prefix = f"{prefix}_{nice_name}"

        if isinstance(ast_node, ast.Assignment):
            if isinstance(ast_node.target, ast.AttributeAccess):
                input_port = self._attribute_access_to_graph(
                    ast_node.target, as_output_port=False
                )
                output_port = self.ast_to_graph(ast_node.value, prefix, name)

                if input_port.connection is not None:
                    self.graph.disconnect(input_port)
                self.graph.connect(output_port, input_port)
                return output_port

            if isinstance(ast_node.target, ast.Identifier):
                name = ast_node.target.name
                output_port = self.ast_to_graph(ast_node.value, prefix, name)
                self.variables[ast_node.target.name] = output_port
                return output_port

        if isinstance(ast_node, ast.AttributeAccess):
            port = self._attribute_access_to_graph(ast_node=ast_node)

            return port

        if isinstance(ast_node, ast.BinaryOperation):
            left_port = self.ast_to_graph(ast_node.left, prefix, name)
            right_port = self.ast_to_graph(ast_node.right, prefix, name)

            node = self.graph.add_node(
                f"{full_prefix}{ast_node.operation_.name}",
                ast_node.operation_,
                ast_node.signature,
            )

            # add ports
            left_input = ast_node.left
            right_input = ast_node.right
            for input, port in zip([left_input, right_input], [left_port, right_port]):
                input_port = node.add_input(type_=input.type_)
                self.graph.connect(port, input_port)
            output = node.add_output(type_=ast_node.type_)

            return output

        if isinstance(ast_node, ast.FunctionCall):
            node = self.graph.add_node(
                f"{full_prefix}{ast_node.function.name}",
                ast_node.operation_,
                ast_node.signature,
            )

            for attribute in ast_node.arguments:
                child_port = self.ast_to_graph(attribute, prefix, name)
                input_port = node.add_input(attribute.type_)

                self.graph.connect(child_port, input_port)

            output = node.add_output(type_=ast_node.type_)

            return output

        if isinstance(ast_node, ast.Identifier):
            if ast_node.name not in self.variables:
                raise RuntimeError(f"variable {ast_node.name} not assigned before use")
            return self.variables[ast_node.name]

        if isinstance(ast_node, ast.Literal):
            node = self.graph.add_node(
                node=ConstNode(
                    name=self.graph.get_next_numeric_name(
                        f"{ast_node.type_.name}Const"
                    ),
                    type_=ast_node.type_,
                    value=ast_node.value,
                )
            )
            port = node.output_port

            return port

        if isinstance(ast_node, ast.Program):
            first_node = None
            for node in ast_node.statments:
                first_node = self.ast_to_graph(node, prefix, name)
            return first_node

        raise ValueError(f"ast node type not supported: {ast_node}")

    def _attribute_access_to_graph(
        self, ast_node: ast.AttributeAccess, as_output_port=True
    ) -> Port:
        """Convert a backend attribute access into an input or output port."""
        name = ast_node.node.name

        node = self.graph.add_node(node=BackendNode(name=name))

        attributes = []
        for attribute in ast_node.attributes:
            if isinstance(attribute, ast.Literal):
                attributes.append(attribute.value)
            elif isinstance(attribute, ast.Identifier):
                attributes.append(attribute.name)
        name = "".join([f"[{x}]" for x in attributes])

        ports = node.outputs if as_output_port else node.inputs
        if name in ports:
            return ports[name]

        port = None
        if as_output_port:
            port = node.add_output(type_=ast_node.type_, name=name)
            port.attribute_list = attributes
        else:
            port = node.add_input(type_=ast_node.type_, name=name)
            port.attribute_list = attributes

        return port

    def optimize_graph(self, prefix: str, name: str):
        """Repeatedly apply backend optimization passes to the graph."""
        changed = True
        iterations = 0
        while changed and iterations < 300:
            iterations += 1
            changed = False

            for (
                backend_node_optimize
            ) in self.backend.resolve_backend_node_optimization():
                changed |= self._flatten_operation(backend_node_optimize, prefix, name)

                changed |= self._simplify_operation(backend_node_optimize, prefix, name)

            changed |= self._eliminate_identity_operations()

            changed |= self._combine_constants()

    def _simplify_operation(
        self, backend_node_optimize: BackendNodeOptimization, prefix: str, name: str
    ) -> bool:
        """Converts back to simpler functions ie sum -> add if applicable

        Args:
            backend_node_optimize (BackendNodeOptimization):

        Returns:
            bool:
        """
        changed = False

        nice_name = f"{name}_" if name != "" else ""
        full_prefix = f"{prefix}_{nice_name}"

        simple_op = [
            x
            for x in backend_node_optimize.checked_ops
            if x != backend_node_optimize.operand
        ]
        if not simple_op:
            return changed
        simple_op = simple_op[0]
        for node in self.graph.get_nodes():
            if node.operation != backend_node_optimize.operand:
                continue
            _, signature = match_signature(simple_op, node.get_signature())
            if signature is not None:
                changed = True
                key = node.name
                self.graph.nodes.pop(key)
                node.name = self.graph.get_next_numeric_name(
                    f"{full_prefix}{simple_op.name}"
                )
                node.operation_signature = signature
                node.operation = simple_op
                self.graph.nodes[node.name] = node

        return changed

    def _flatten_operation(
        self, backend_node_optimize: BackendNodeOptimization, prefix: str, name: str
    ) -> bool:
        """Flatten chains of compatible operations into one operation node."""
        nice_name = f"{name}_" if name != "" else ""
        full_prefix = f"{prefix}_{nice_name}"

        changed = False
        deleted_nodes = []
        replaced_ops = backend_node_optimize.checked_ops

        for node in list(self.graph.get_nodes()):
            # if node is deleted
            if (
                node in deleted_nodes
                or node.get_operation_signature() is None
                or node.operation not in replaced_ops
            ):
                continue

            # Get signature
            _, check_signature = match_signature(
                backend_node_optimize.operand, node.get_operation_signature()
            )

            # Get top node
            top_node = self.graph.get_upstream_node(node, replaced_ops, check_signature)
            if top_node == node or top_node is None:
                continue

            # Traverse graph and get ports and nodes
            nodes, output_ports = self._traverse_flatten_nodes(
                top_node, replaced_ops, check_signature
            )
            if len(nodes) == 1:
                continue

            changed = True

            # Getting top node connections
            dest_connections = self.graph.output_dest_ports(top_node)
            top_node_outputs = list(top_node.outputs.values())[0]
            output_port_type = top_node_outputs.type_

            # delete nodes
            deleted_nodes.extend(nodes)
            changed = True
            for curr_node in nodes:
                self.graph.delete_node(curr_node)

            # Add new merge node
            merge_op = backend_node_optimize.operand
            added_node = self.graph.add_node(
                name=f"{full_prefix}{merge_op.name}",
                operation_=merge_op,
                signature=check_signature,
            )

            # adding input ports and connecting them to other port for new node
            for output_port in output_ports:
                added_input = added_node.add_input(output_port.type_)
                self.graph.connect(output_port, added_input)

            # connecting new port to everything what the old max port was connected to before
            dest_port = added_node.add_output(output_port_type)
            for dest in dest_connections:
                self.graph.connect(dest_port, dest)

            # remapping top node output in variable dict
            for key in self.variables:
                if top_node_outputs == self.variables[key]:
                    self.variables[key] = dest_port

        return changed

    def _traverse_flatten_nodes(
        self,
        node: Node,
        operations: list[Operation],
        check_signature: Signature | Operation,
    ) -> tuple[list[Node], list[OutputPort]]:
        """Collect a compatible operation chain and its external inputs."""
        nodes = list()
        output_ports = list()

        _, signature = match_signature(check_signature, node.get_signature())
        if signature is None:
            return [], []

        for input_port in self.graph.input_src_ports(node):
            if input_port.node.operation in operations:
                child_nodes, child_output_ports = self._traverse_flatten_nodes(
                    input_port.node, operations, check_signature
                )
                nodes.extend(child_nodes)
                output_ports.extend(child_output_ports)
            else:
                output_ports.append(input_port)

        nodes.append(node)
        return nodes, output_ports

    def _eliminate_identity_operations(self) -> bool:
        """Remove identity constants and collapse resulting single-input nodes."""
        changed = False
        deleted_nodes = []
        for node in list(self.graph.get_nodes()):
            if node in deleted_nodes:
                continue
            identity_val = None
            for backend_optimize in self.backend.resolve_backend_node_optimization():
                if node.operation in backend_optimize.checked_ops:
                    identity_val = backend_optimize.identity_value
            if identity_val is None:
                continue

            for input_port in list(node.inputs.values()):
                if input_port.connection is None:
                    continue
                source_port = input_port.connection.source
                source_node = input_port.connection.source.node

                if isinstance(source_node, ConstNode):
                    if source_node.value == identity_val:
                        changed = True
                        self.graph.delete_port(input_port)
                        if len(list(source_port.connections.values())) == 0:
                            deleted_nodes.append(source_node)
                            self.graph.delete_node(source_node)

            changed |= self.graph.collapse_single_input_node(node)

        return changed

    def _combine_constants(self) -> bool:
        """Evaluate operations whose inputs are all compile-time constants."""
        changed = False
        deleted_nodes = []
        for node in list(self.graph.get_nodes()):
            if node in deleted_nodes:
                continue

            # input connections
            input_const_connections = []
            # if its commutative
            if (
                node.get_operation_signature() is not None
                and node.get_operation_signature().commutative
            ):
                input_const_connections = [
                    [
                        input.connection
                        for input in node.inputs.values()
                        if input.connection is not None
                        and isinstance(input.connection.source.node, ConstNode)
                    ]
                ]
            # not commutative
            else:
                input_current_grp = []
                for input in list(node.inputs.values()):
                    if input.connection is not None and isinstance(
                        input.connection.source.node, ConstNode
                    ):
                        input_current_grp.append(input.connection)
                    elif input_current_grp:
                        input_const_connections.append(input_current_grp)
                        input_current_grp = []

                if input_current_grp:
                    input_const_connections.append(input_current_grp)

            if (
                len(input_const_connections) <= 0
                or len(input_const_connections[0]) <= 1
            ):
                continue

            # if it's a constructed data type
            constructor = self.backend.resolve_constructor(node.operation.name)
            if constructor is not None:
                if len(input_const_connections) not in constructor.num_elements:
                    continue

                changed = True
                val = [x.source.node.value for x in input_const_connections]
                val = constructor.math_class.from_values(*val)

                type_ = constructor.attr_type

                for connection in input_const_connections:
                    deleted_nodes.append(connection.source.node)
                    self.graph.disconnect(connection)
                    self.graph.delete_port(connection.destination)
                    if (
                        len(list(self.graph.output_dest_ports(connection.source.node)))
                        == 0
                    ):
                        self.graph.delete_node(connection.source.node)

                new_const = self.graph.add_node(
                    node=ConstNode(
                        self.graph.get_next_numeric_name(f"{type_.name}Const"),
                        type_=type_,
                        value=val,
                    )
                )
                input_port = node.add_input(type_=type_)
                self.graph.connect(new_const.output_port, input_port)
                continue

            # Only fold operations with an implemented constant evaluator.
            # Other functions must retain each positional argument.
            if node.operation not in (
                ops_math.ADD,
                ops_math.SUM,
                ops_math.MULTIPLY,
                ops_math.PRODUCT,
            ):
                continue

            for cluster in input_const_connections:
                changed = True
                first_connection = cluster[0]
                first_const = cluster[0].source.node

                if len(cluster) <= 1:
                    continue

                val = None
                type_ = infer_return_type([x.source.type_ for x in cluster])

                for connection in cluster:
                    if val is None:
                        val = connection.source.node.value
                    elif node.operation in (ops_math.ADD, ops_math.SUM):
                        val = val + connection.source.node.value
                    elif node.operation in (ops_math.MULTIPLY, ops_math.PRODUCT):
                        val = val * connection.source.node.value

                first_connection.destination.type_ = type_
                first_connection.source.type_ = type_
                first_const.value = val

                for connection in cluster[1:]:
                    deleted_nodes.append(connection.source.node)
                    self.graph.disconnect(connection)
                    self.graph.delete_port(connection.destination)
                    if (
                        len(list(self.graph.output_dest_ports(connection.source.node)))
                        == 0
                    ):
                        self.graph.delete_node(connection.source.node)

            changed |= self.graph.collapse_single_input_node(node)

        return changed
