import contextlib
import contextvars
import functools
import hashlib
import itertools
import time
from typing import (
    Callable,
    Concatenate,
    Generator,
    Iterable,
    Literal,
    ParamSpec,
    ContextManager,
    TypeVar,
)

from ._get_name import get_name
from ._tree_status import TreeStatus
from ._ctx import IdType, update_name
from . import viz, _ctx

BlackboardType = TypeVar("BlackboardType")
TreeTickFunction = Callable[[BlackboardType], TreeStatus]
TreeNode = ContextManager[TreeTickFunction[BlackboardType]]

RUNNING = TreeStatus.RUNNING
SUCCESS = TreeStatus.SUCCESS
FAILURE = TreeStatus.FAILURE

P = ParamSpec("P")
T = TypeVar("T")


class BTreenyRuntimeError(RuntimeError):
    pass


class BehaviourCompleteError(BTreenyRuntimeError):
    """Raised if an action is `tick`-ed after having run to completion."""

    pass


# Currently unused but with planned use
class ReusedActionError(BTreenyRuntimeError):
    """Raised when a node instance is entered more than once."""


@contextlib.contextmanager
def _manage_call_stack(
    node_id: IdType | None, name: str
) -> Generator[IdType, None, None]:
    # When we setup this action, set it on the call stack
    parent = _ctx.call_stack.get()
    _tree_graph = _ctx.tree_graph.get() or {}
    parents_children = _tree_graph.setdefault(parent, [])
    if node_id is None:
        h = hashlib.sha256()
        if parent is None:
            h.update(b"__root")
        else:
            h.update(parent)
        # Encode the number of previous children using a 64-bit big-endigan
        h.update(len(parents_children).to_bytes(length=8, byteorder="big"))
        node_id = h.digest()

    _id_map = _ctx.id_map.get() or {}
    _id_map[node_id] = name
    _ctx.id_map.set(_id_map)
    # parent = None if len(stack) == 0 else stack[-1]
    _ctx.call_stack.set(node_id)
    # Add this to the node graph
    parents_children.append(node_id)
    _ctx.tree_graph.set(_tree_graph)
    try:
        yield node_id
    finally:
        # Finally ensures that even if an issue occurs
        # during action setup the next action is not
        # then nested under the erroring action
        _ctx.call_stack.set(parent)


class _SingleUseNode:
    """Wraps a node context manager so re-entry gives a useful error."""

    __slots__ = ("_cm", "_name", "_used")

    def __init__(self, cm: contextlib.AbstractContextManager, name: str):
        self._cm = cm
        self._name = name
        self._used = False

    def __repr__(self) -> str:
        return f"<btreeny node {self._name!r}>"

    def __enter__(self):
        if self._used:
            raise ReusedActionError(
                f"Node {self._name!r} has already been used. Every node in a "
                f"tree must be its own instance. To run one more than once, "
                f"pass a factory that builds a fresh node - "
                f"`lambda: {self._name}()` rather than `{self._name}()`."
            )
        self._used = True
        return self._cm.__enter__()

    def __exit__(self, *exc_info):
        return self._cm.__exit__(*exc_info)


def _check_distinct(nodes: tuple[object, ...], parent: str) -> None:
    """Fail at construction if one instance was passed twice to a composite."""
    seen: dict[int, int] = {}
    for i, node in enumerate(nodes):
        if (first := seen.get(id(node))) is not None:
            name = getattr(node, "_name", None) or type(node).__name__
            raise ReusedActionError(
                f"{parent} was given the same node instance ({name!r}) as both "
                f"child {first} and child {i}. Every node must be its own "
                f"instance - call the action twice rather than reusing a value."
            )
        seen[id(node)] = i


def action(
    func: Callable[
        Concatenate[IdType, P], Generator[TreeTickFunction[BlackboardType], None, None]
    ],
    name: str | None = None,
) -> Callable[P, TreeNode[BlackboardType]]:
    self_name = name if name is not None else get_name(func)

    f = contextlib.contextmanager(func)

    @functools.wraps(func)
    def inner(
        *args: P.args, **kwargs: P.kwargs
    ) -> Generator[TreeTickFunction[BlackboardType], None, None]:
        # Each invocation of the action function gets a new ID
        with _manage_call_stack(None, self_name) as managed_node_id:
            with f(managed_node_id, *args, **kwargs) as action:

                @functools.wraps(action)
                def action_func(blackboard: BlackboardType) -> TreeStatus:
                    result = action(blackboard)
                    _tree_status = _ctx.tree_status.get() or {}
                    _tree_status[managed_node_id] = result
                    _ctx.tree_status.set(_tree_status)
                    return result

                yield action_func

    _make = contextlib.contextmanager(inner)

    @functools.wraps(inner)
    def make(*args: P.args, **kwargs: P.kwargs) -> TreeNode[BlackboardType]:
        return _SingleUseNode(_make(*args, **kwargs), self_name)

    return make


def simple_action(
    f: TreeTickFunction[BlackboardType],
) -> Callable[[], TreeNode[BlackboardType]]:
    @action
    @functools.wraps(f)
    def _inner(node_id: IdType):
        yield f

    return _inner


@contextlib.contextmanager
def _with_stack_reset(f: TreeNode[BlackboardType]):
    """Reset the stack to a known state before calling the tick function of this child.
    Enables more complex stack manipulation (e.g. as required for `parallel`)

    We try to avoid needing this wrapper as it adds overhead to function calls.
    """
    with f as tick:
        # Set the expected call stack at the start of running this action
        action_stack = _ctx.call_stack.get()

        @functools.wraps(tick)
        def _inner(b: BlackboardType):
            nonlocal action_stack
            # Fetch the current call stack
            current_stack = _ctx.call_stack.get()
            # Set it to the expected value
            _ctx.call_stack.set(action_stack)
            # Call the tick
            result = tick(b)
            # Update the expected stack
            action_stack = _ctx.call_stack.get()
            # Reset before returning
            _ctx.call_stack.set(current_stack)
            return result

        yield _inner
        # Reset to the actions stack so that the action can do teardown properly
        _ctx.call_stack.set(action_stack)


# ------------------------------------------------------------------------------
# Control flow
# ------------------------------------------------------------------------------


@action
def sequential(
    node_id: IdType, *children: TreeNode[BlackboardType]
) -> Generator[TreeTickFunction[BlackboardType], None, None]:
    _check_distinct(children, "sequential")

    def gen() -> Generator[TreeStatus, BlackboardType, None]:
        blackboard = yield TreeStatus.RUNNING
        for child_context_manager in children:
            with child_context_manager as child_action:
                while (result := child_action(blackboard)) == TreeStatus.RUNNING:
                    blackboard = yield TreeStatus.RUNNING
                if result == TreeStatus.FAILURE:
                    yield result
                    return
        yield TreeStatus.SUCCESS
        return

    stepper = gen()
    next(stepper)

    def inner(blackboard: BlackboardType) -> TreeStatus:
        nonlocal stepper
        try:
            return stepper.send(blackboard)
        except StopIteration:
            # Raise an exception if we try to tick the tree when it's finished
            raise BehaviourCompleteError("Ticked a finished behaviour.")

    try:
        yield inner
    finally:
        stepper.close()


@action
def fallback(
    node_id: IdType, *children: TreeNode[BlackboardType]
) -> Generator[TreeTickFunction[BlackboardType], None, None]:
    _check_distinct(children, "fallback")

    def gen() -> Generator[TreeStatus, BlackboardType, None]:
        blackboard = yield TreeStatus.RUNNING
        for child_context_manager in children:
            with child_context_manager as child_action:
                while (result := child_action(blackboard)) == TreeStatus.RUNNING:
                    blackboard = yield TreeStatus.RUNNING
                if result == TreeStatus.SUCCESS:
                    yield result
                    return
        yield TreeStatus.FAILURE
        return

    stepper = gen()
    next(stepper)

    def inner(blackboard: BlackboardType):
        nonlocal stepper
        try:
            return stepper.send(blackboard)
        except StopIteration:
            # Raise an exception if we try to tick the tree when it's finished
            raise BehaviourCompleteError("Ticked a finished behaviour.")

    try:
        yield inner
    finally:
        stepper.close()


@action
def repeat(
    node_id: IdType,
    action_factory: Callable[[], TreeNode[BlackboardType]],
    continue_if: Literal[TreeStatus.SUCCESS, TreeStatus.FAILURE],
    count: int | None = None,
) -> Generator[TreeTickFunction[BlackboardType], None, None]:
    """Repeat an action while it returns a specific value (success or failure).

    Parameters
    ----------
    action_factory: () -> TreeNode[BlackboardType]
        A function used to generate the action node to repeat. This needs to be a
        function as we perform action setup and teardown on each repeat.
    count: int, default=None
        The number of repeats to try. If `None` then repeat to failure.
    continue_if: TreeStatus.SUCCESS | TreeStatus.FAILURE
        The return value which should trigger a repeat
    """
    # Create children which is an inf
    if count is None:
        children = map(lambda factory: factory(), itertools.repeat(action_factory))
    else:
        children = map(
            lambda factory: factory(), itertools.repeat(action_factory, count)
        )

    def gen() -> Generator[TreeStatus, BlackboardType, None]:
        blackboard = yield TreeStatus.RUNNING
        result = TreeStatus.SUCCESS
        for i, child_context_manager in enumerate(children):
            # Clear any existing children tree graph for this node - this will result in child nodes overriding
            # IDs of previous repetitions.
            _ctx.clear_subtree(node_id)
            with child_context_manager as child_action:
                while (result := child_action(blackboard)) == TreeStatus.RUNNING:
                    blackboard = yield TreeStatus.RUNNING
                if result == continue_if:
                    # If this is the last child then return
                    if count is not None and i >= count - 1:
                        yield result
                        return
                    # Note that we do not immediately move to the next child, instead
                    # returning a RUNNING and waiting for the next tick to move on.
                    # This avoids infinite loops!
                    blackboard = yield TreeStatus.RUNNING
                    continue
                else:
                    yield result
                return
        yield result
        return

    stepper = gen()
    next(stepper)

    def inner(blackboard: BlackboardType):
        nonlocal stepper
        try:
            return stepper.send(blackboard)
        except StopIteration:
            # Raise an exception if we try to tick the tree when it's finished
            raise BehaviourCompleteError("Ticked a finished behaviour.")

    try:
        yield inner
    finally:
        stepper.close()


def retry(
    action_factory: Callable[[], TreeNode[BlackboardType]],
    count: int | None = None,
) -> TreeNode[BlackboardType]:
    """Retry an action, as generated by `action_factory`, up to `count` times
    if it returns a `FAILURE`.

    If `count` is `None`, continue indefinitely.
    """
    return repeat(action_factory, continue_if=TreeStatus.FAILURE, count=count)


def redo(
    action_factory: Callable[[], TreeNode[BlackboardType]],
    count: int | None = None,
) -> TreeNode[BlackboardType]:
    """Redo an action, as generated by `action_factory`, up to `count` times
    if it returns a `SUCCESS`.

    If `count` is `None`, continue indefinitely.
    """
    return repeat(action_factory, continue_if=TreeStatus.SUCCESS, count=count)


@action
def remap(
    node_id: IdType,
    child: TreeNode[BlackboardType],
    mapping: dict[TreeStatus, TreeStatus],
) -> Generator[TreeTickFunction[BlackboardType], None, None]:
    with child as action:

        def inner(blackboard: BlackboardType) -> TreeStatus:
            result = action(blackboard)
            return mapping.get(result, result)

        yield inner


@action
def swap(
    node_id: IdType,
    child: TreeNode[BlackboardType],
    *,
    from_: TreeStatus,
    to: TreeStatus,
) -> Generator[TreeTickFunction[BlackboardType], None, None]:
    if from_ == to:
        raise ValueError(f"Cannot swap {from_} with itself")
    with remap(child, {from_: to, to: from_}) as action:
        yield action


@action
def always_return(
    node_id: IdType,
    child: TreeNode[BlackboardType],
    *,
    always_return: TreeStatus,
) -> Generator[TreeTickFunction[BlackboardType], None, None]:
    with child as action:

        def inner(blackboard: BlackboardType) -> TreeStatus:
            _ = action(blackboard)
            return always_return

        yield inner


KeyType = TypeVar("KeyType")


@action
def keyed(
    node_id: IdType,
    key_fn: Callable[[BlackboardType], KeyType],
    value_fn: Callable[[KeyType], TreeNode[BlackboardType]],
) -> Generator[TreeTickFunction[BlackboardType], None, None]:
    """The most general, and most easy to mis-use action that BTreeny provides.

    This action allows you to dynamically create and return "action keys" from a
    blackboard. Whenever the action key changes, the current sub-tree is torn down
    and a new sub-tree is created using the `value_fn` function.

    Action lifecycle hooks are run, so some measure of cleanup is possible, but we
    do not wait for an action to stop RUNNING before switching. It's entirely
    possible to build yourself into some kind of corrupted state - be warned!

    TL;DR - you should probably explore other tree compositions before reaching for
    this!
    """
    with contextlib.ExitStack() as stack:
        last_key_set: bool = False
        last_key: KeyType | None = None
        tick: Callable[[BlackboardType], TreeStatus] | None = None
        key_id_map: dict[KeyType, int] = {}

        def _inner(blackboard: BlackboardType):
            nonlocal tick, last_key_set, last_key, key_id_map
            key = key_fn(blackboard)
            if (not last_key_set) or key != last_key:
                last_key_set = True
                last_key = key
                # Exit the current action
                stack.close()
                # Mark all children as cancelled
                _ctx.cancel_running_children(node_id)
                current_tree_graph = _ctx.tree_graph.get()
                assert current_tree_graph is not None
                keyed_children = current_tree_graph.get(node_id, [])

                if (prev_index := key_id_map.get(key, None)) is not None:
                    # If we have previously seen this key - reuse the child
                    # index it was in. This reduces the possibility of
                    # unbounded memory growth.
                    # Achieve this by temporarily popping any children to the right
                    # of this key
                    current_tree_graph[node_id] = keyed_children[:prev_index]
                    _ctx.tree_graph.set(current_tree_graph)
                    to_append = keyed_children[prev_index + 1 :]
                else:
                    key_id_map[key] = len(keyed_children)
                    to_append = []

                # Set up the new action
                action = value_fn(key)
                tick = stack.enter_context(action)
                key_action_id = _ctx.call_stack.get()
                assert key_action_id is not None
                _ctx.clear_subtree(key_action_id)
                if len(to_append):
                    current_tree_graph = _ctx.tree_graph.get()
                    assert current_tree_graph is not None
                    current_tree_graph[node_id].extend(to_append)
            assert tick is not None
            return tick(blackboard)

        yield _inner


@action
def switch(
    node_id: IdType,
    check: Callable[[BlackboardType], bool],
    primary: TreeNode[BlackboardType],
    secondary: TreeNode[BlackboardType],
) -> Generator[TreeTickFunction[BlackboardType], None, None]:
    """Run a check on each tick, as soon as the check returns ``False`` move from a "primary"
    mode to an "secondary" mode.

    If the primary mode ticks to completion (returns anything other than RUNNING) without
    the check failing, this composite node will return its response and the tree will progress
    without entering the secondary mode.
    """
    _check_distinct((primary, secondary), "switch")

    def gen() -> Generator[TreeStatus, BlackboardType, None]:
        blackboard = yield TreeStatus.RUNNING
        result = TreeStatus.SUCCESS
        with primary as nominal_action:
            while check(blackboard):
                result = nominal_action(blackboard)
                match result:
                    case TreeStatus.RUNNING:
                        blackboard = yield result
                    case _:
                        # Note that a FAILURE will not trigger the fail-safe!
                        blackboard = yield result
                        return
            # An interrupt has occurred - we should mark all current RUNNING child nodes as cancelled
            _ctx.cancel_running_children(node_id)
        with secondary as failure_action:
            while (result := failure_action(blackboard)) == TreeStatus.RUNNING:
                blackboard = yield TreeStatus.RUNNING
            yield result
        return

    stepper = gen()
    next(stepper)

    def inner(blackboard: BlackboardType):
        nonlocal stepper
        try:
            return stepper.send(blackboard)
        except StopIteration:
            raise BehaviourCompleteError("Ticked a finished behaviour.")

    try:
        yield inner
    finally:
        stepper.close()


def any_running_is_running_allow_max_failures_failures(
    results: Iterable[TreeStatus], max_failures: int = 0
) -> TreeStatus:
    """Given an interable of `TreeStatus` results, return an overall status.

    If any result is `RUNNING`, return `RUNNING`.

    Else if n or more results are `FAILURE`, return `FAILURE`.

    Otherwise return `SUCCESS`.
    """
    n_failing = 0
    for result in results:
        match result:
            case TreeStatus.FAILURE:
                n_failing += 1
            case TreeStatus.RUNNING:
                return TreeStatus.RUNNING
    if n_failing > max_failures:
        return TreeStatus.FAILURE
    return TreeStatus.SUCCESS


@action
def parallel(
    node_id: IdType,
    *children: TreeNode[BlackboardType],
    result_evaluation_function: Callable[
        [list[TreeStatus]], TreeStatus
    ] = any_running_is_running_allow_max_failures_failures,
) -> Generator[TreeTickFunction[BlackboardType], None, None]:
    """Evaluate multiple nodes in parallel.

    The result type is determined by the provided `result_evaluation_function`, which defaults
    to a FAILURE if, when all actions have finished running, one or more have returned `FAILURE`.
    """
    _check_distinct(children, "parallel")
    with contextlib.ExitStack() as stack:
        # We need to be the "parent" of all of these functions
        tick_functions = []
        this_stack = _ctx.call_stack.get()
        for child in children:
            # Reset the call stack
            _ctx.call_stack.set(this_stack)
            # use the _with_stack_reset wrapper to make sure this child manages its call stack properly
            tick_functions.append(stack.enter_context(_with_stack_reset(child)))
        latched: list[TreeStatus | None] = [None for _ in range(len(tick_functions))]
        is_done = False

        def _inner(blackboard: BlackboardType):
            nonlocal is_done
            if is_done:
                raise BehaviourCompleteError("Ticked a finished behaviour.")
            results: list[TreeStatus] = []
            for i, func in enumerate(tick_functions):
                if (prev := latched[i]) is not None:
                    results.append(prev)
                    continue
                r = func(blackboard)
                if r != TreeStatus.RUNNING:
                    latched[i] = r
                results.append(r)
            result = result_evaluation_function(results)
            is_done = result != TreeStatus.RUNNING
            return result

        yield _inner


def runner(f: Callable[P, T]) -> Callable[P, T]:
    @functools.wraps(f)
    def _inner(*a: P.args, **k: P.kwargs) -> T:
        def reset_then_run() -> T:
            _ctx.reset()
            return f(*a, **k)

        ctx = contextvars.copy_context()
        return ctx.run(reset_then_run)

    return _inner


@contextlib.contextmanager
def rate_limit(period_ns: int):
    tick_start = time.monotonic_ns()
    tick_end = tick_start + period_ns
    yield
    # Wait until the expected end time
    time.sleep(max(0, tick_end - time.monotonic_ns()) / 1e9)


__all__ = (
    "action",
    "always_return",
    "BehaviourCompleteError",
    "switch",
    "FAILURE",
    "fallback",
    "IdType",
    "keyed",
    "parallel",
    "rate_limit",
    "redo",
    "remap",
    "repeat",
    "retry",
    "ReusedActionError",
    "runner",
    "RUNNING",
    "sequential",
    "simple_action",
    "SUCCESS",
    "swap",
    "TreeNode",
    "TreeStatus",
    "update_name",
    "viz",
)
