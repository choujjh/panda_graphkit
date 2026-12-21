"""Type analysis and semantic checking for expression AST nodes.

This module provides the `Analyzer` class which traverses an AST and
performs type checking, type inference, and semantic validation. It
resolves operations and attributes using the backend, and infers
numeric return types based on input argument types.
"""

from . import ast
from ..core import STRING, FLOAT, INT, check_signature
from ..backend import base
from ..operations import VECTOR


class Analyzer:
    """Analyzes and type-checks expression AST nodes.

    The analyzer traverses an AST and assigns type information to nodes,
    validates operations against their signatures, and infers types for
    function calls and binary operations.

    Attributes:
        backend: The backend used to resolve operations and attributes.
        variables: Dict mapping variable names to their AST nodes for lookup.
    """

    def __init__(self, backend: base.Backend, backend_variables=None):
        """Initialize the analyzer with a backend.

        Args:
            backend: The backend to use for resolving operations and attributes.
        """
        self.backend = backend
        self.backend_variables = backend_variables or {}
        self.variables = {}

        self._initialize_variables()
        self.input_bindings = dict(self.variables)

    def _initialize_variables(self) -> None:
        """Normalize external values into typed input expressions."""
        for key, value in self.backend_variables.items():
            self.variables[key] = self._input_to_ast(value, key)

    def _input_to_ast(self, value, name: str) -> ast.ASTNode:
        """Preserve live references and assemble three scalar inputs as a vector."""
        ref = self.backend.resolve_reference(value)
        if ref is not value:
            node = ast.Identifier(ref[0])
            attrs = [
                ast.Literal(int(x))
                if isinstance(x, int) or str(x).isdigit()
                else ast.Identifier(x)
                for x in ref[1:]
            ]
            result = ast.AttributeAccess(node=node, attributes=attrs)
            if attrs:
                result.type_ = self.backend.resolve_attribute_type(node, attrs)
            return result

        if isinstance(value, (list, tuple)):
            if len(value) != 3:
                raise TypeError(
                    f"Vector input {name!r} requires exactly three scalar components"
                )
            components = []
            for index, component in enumerate(value):
                component_name = f"{name}[{index}]"
                if isinstance(component, (list, tuple, str, bool)):
                    raise TypeError(
                        f"Vector component {component_name!r} must be numeric or a scalar attribute"
                    )
                argument = self._input_to_ast(component, component_name)
                if argument.type_ not in (FLOAT, INT):
                    raise TypeError(
                        f"Vector component {component_name!r} must be numeric or a scalar attribute"
                    )
                components.append(argument)
            result = ast.FunctionCall(
                function=ast.Identifier(VECTOR.name), arguments=components
            )
            self._resolve_function_call(result)
            return result

        result = ast.Literal(value)
        self.analyze_literal(result)
        return result

    def analyze(self, node):
        """Analyze an AST node and assign type information.

        Dispatches to specialized analysis methods based on node type
        (literals, binary operations, function calls, etc.).

        Args:
            node: An AST node to analyze.

        Returns:
            The inferred type of the node.

        Raises:
            NameError: If an undefined variable is referenced.
            TypeError: If the node type is unsupported.
        """
        if isinstance(node, ast.Literal):
            return self.analyze_literal(node)

        if isinstance(node, ast.BinaryOperation):
            return self.analyze_binary(node)

        if isinstance(node, ast.FunctionCall):
            return self.analyze_function_call(node)

        if isinstance(node, ast.Identifier):
            if node.name in self.variables:
                if self.variables[node.name].type_ is None:
                    self.analyze(self.variables[node.name])
                    node.type_ = self.variables[node.name].type_
                else:
                    node.type_ = self.variables[node.name].type_
                return node.type_
            else:
                raise NameError(f"Undefined variable: {node.name}")

        if isinstance(node, ast.AttributeAccess):
            return self.analyze_attribute_access(node)

        if isinstance(node, ast.Assignment):
            return self.analyze_assignment(node)

        if isinstance(node, ast.Program):
            return self.analyze_program(node)

        raise TypeError(f"Unsupported AST node: {type(node).__name__}")

    def analyze_literal(self, node: ast.Literal):
        """Analyze a literal node and determine its type.

        Infers the type based on the Python value (int, float, str).
        For numeric strings, determines if they are INT or FLOAT.

        Args:
            node: A Literal AST node.

        Raises:
            TypeError: If the literal type cannot be determined.
        """
        value = node.value

        str_type = STRING
        float_type = FLOAT
        int_type = INT

        if isinstance(value, int):
            node.type_ = int_type
        if isinstance(value, float):
            node.type_ = float_type

        if isinstance(value, str):
            if len(value) == 0:
                node.type_ = str_type
            if value[0] not in "-+":
                node.type_ = str_type
            decimal_count = value.count(".")
            if decimal_count > 1:
                node.type_ = str_type
            for char in value[1:]:
                if not char.isdigit() and char != ".":
                    node.type_ = str_type
            if decimal_count == 1 and value.find(".") != len(value) - 1:
                node.type_ = float_type
            else:
                node.type_ = int_type

        if node.type_ is None:
            raise TypeError(f"Unsupported literal type: {type(node.value).__name__}")
        return node.type_

    def analyze_binary(self, node: ast.BinaryOperation):
        """Analyze a binary operation node.

        Recursively analyzes left and right operands, resolves the operation
        from the backend, and checks if the operand types match a signature.

        Args:
            node: A BinaryOperation AST node.

        Returns:
            The inferred return type of the operation.
        """
        self.analyze(node.left)
        self.analyze(node.right)

        left_type = node.left.type_
        right_type = node.right.type_

        operation_ = self.backend.resolve_operation(node.operation)

        signature_check, signature = check_signature(
            operation_, [left_type, right_type]
        )
        if signature_check is not None:
            node.type_ = signature_check
            node.operation_ = operation_
            node.signature = signature

        return node.type_

    def analyze_function_call(self, node: ast.FunctionCall):
        """Analyze a function call node.

        Recursively analyzes all arguments, resolves the function name to
        an operation from the backend, and checks if argument types match
        a signature.

        Args:
            node: A FunctionCall AST node.

        Returns:
            The inferred return type of the function.

        Raises:
            TypeError: If the function is not an Identifier.
        """
        for argument in node.arguments:
            self.analyze(argument)

        return self._resolve_function_call(node)

    def _resolve_function_call(self, node: ast.FunctionCall):
        """Resolve a call whose arguments already have validated types."""
        if isinstance(node.function, ast.Identifier):
            operation_ = self.backend.resolve_operation(node.function.name)
        else:
            raise TypeError(
                f"Unsupported function type: {type(node.function).__name__}"
            )

        signature_check, signature = check_signature(
            operation_, [arg.type_ for arg in node.arguments]
        )
        if signature_check is not None:
            node.type_ = signature_check
            node.operation_ = operation_
            node.signature = signature

        return node.type_

    def analyze_attribute_access(self, node: ast.AttributeAccess):
        """Analyze an attribute access node.

        Uses the backend to resolve the type of an attribute chain
        (e.g., obj.attr1.attr2) and assigns it to the node.

        Args:
            node: An AttributeAccess AST node.
        """
        if node.node.name in self.variables:
            var = node.node.name
            if not isinstance(self.variables[var], ast.AttributeAccess):
                raise TypeError(f"Variable {var!r} is not a backend reference")
            node.node = self.variables[var].node
            node.attributes = [*self.variables[var].attributes, *node.attributes]
        if not node.attributes:
            raise TypeError(
                "A backend node input must be accessed through an attribute"
            )
        type_ = self.backend.resolve_attribute_type(node.node, node.attributes)
        node.type_ = type_
        return node.type_

    def analyze_assignment(self, node: ast.Assignment):
        """Analyze an assignment node.

        Analyzes the right-hand side value, stores the binding in the
        variables dict if assigning to an identifier, and assigns the
        value's type to the assignment node.

        Args:
            node: An Assignment AST node.
        """
        self.analyze(node.value)
        if isinstance(node.target, ast.Identifier):
            target_name = node.target.name
            binding = self.input_bindings.get(target_name)
            if isinstance(binding, ast.AttributeAccess):
                if not binding.attributes:
                    raise TypeError(
                        f"Cannot assign to backend node {target_name!r}; select an attribute"
                    )
                node.target = ast.AttributeAccess(
                    node=binding.node,
                    attributes=list(binding.attributes),
                    type_=binding.type_,
                )
            else:
                self.variables[target_name] = node.value
        elif isinstance(node.target, ast.AttributeAccess):
            self.analyze_attribute_access(node.target)
        else:
            raise TypeError("Assignment target must be a variable or backend attribute")

        node.type_ = node.value.type_

    def analyze_program(self, node: ast.Program):
        """Analyze a program node containing multiple statements.

        Recursively analyzes each statement in the program.

        Args:
            node: A Program AST node.
        """
        for statement in node.statments:
            self.analyze(statement)
