#  ------------------------------------------------------------------
#   Copyright 2024 Karelics Oy
#
#   Licensed under the Apache License, Version 2.0 (the "License");
#   you may not use this file except in compliance with the License.
#   You may obtain a copy of the License at
#
#       http://www.apache.org/licenses/LICENSE-2.0
#
#   Unless required by applicable law or agreed to in writing, software
#   distributed under the License is distributed on an "AS IS" BASIS,
#   WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#   See the License for the specific language governing permissions and
#   limitations under the License.
#  ------------------------------------------------------------------

import functools
import time

# ROS
import rclpy
from rclpy.action.server import ActionServer, CancelResponse, GoalResponse, ServerGoalHandle
from rclpy.callback_groups import MutuallyExclusiveCallbackGroup, ReentrantCallbackGroup
from rclpy.node import Node
from rclpy.service import Service

# ROS messages
from example_interfaces.action import Fibonacci
from example_interfaces.srv import AddTwoInts


def create_fib_action_server(
    node: Node,
    action_name: str,
    on_cancel: str = "cancel",
    cancel_delay: float = 0.0,
    accept_delay: float = 0.0,
) -> ActionServer:
    """Action server that execution time depends on the given Fibonacci goal.

    Aborts the goal if the order is less than 0.

    The returned server has `goal_request_times` and `cancel_request_times` lists with the `time.monotonic()` of every
    goal request and cancel request it received. A goal request is recorded when it arrives, before `accept_delay`.

    :param node: Node that hosts the server.
    :param action_name: Name of the action.
    :param on_cancel: How the server ends a goal after a cancel request. "cancel" cancels it (the correct behaviour),
        "succeed" succeeds it with the sequence computed so far, and "abort" aborts it.
    :param cancel_delay: Seconds between the server accepting a cancel request and ending the goal.
    :param accept_delay: Seconds the server takes to answer a goal request, delaying the goal response to the client.
    :raises ValueError: If on_cancel is not one of ["cancel", "succeed", "abort"].
    """
    if on_cancel not in ("cancel", "succeed", "abort"):
        raise ValueError(f"Unknown on_cancel: {on_cancel}")
    goal_request_times: list[float] = []
    cancel_request_times: list[float] = []
    server = ActionServer(
        node=node,
        action_type=Fibonacci,
        action_name=action_name,
        execute_callback=functools.partial(_execute_cb, on_cancel=on_cancel, cancel_delay=cancel_delay),
        goal_callback=functools.partial(_goal_cb, accept_delay=accept_delay, goal_request_times=goal_request_times),
        cancel_callback=functools.partial(_cancel_cb, cancel_request_times=cancel_request_times),
        callback_group=ReentrantCallbackGroup(),
    )
    server.goal_request_times = goal_request_times
    server.cancel_request_times = cancel_request_times
    return server


def _goal_cb(_goal_request, accept_delay: float, goal_request_times: list[float]) -> GoalResponse:
    goal_request_times.append(time.monotonic())
    time.sleep(accept_delay)
    return GoalResponse.ACCEPT


def _cancel_cb(_goal_handle, cancel_request_times: list[float]) -> CancelResponse:
    cancel_request_times.append(time.monotonic())
    return CancelResponse.ACCEPT


def _execute_cb(
    goal_handle: ServerGoalHandle, on_cancel: str = "cancel", cancel_delay: float = 0.0
) -> Fibonacci.Result:
    """Implementation of the fibonacci action server."""
    request = goal_handle.request
    result = Fibonacci.Result()

    if request.order < 0:
        goal_handle.abort()
        return result

    # Append the seeds for the Fibonacci sequence
    feedback_msg = Fibonacci.Feedback()
    feedback_msg.sequence = [0, 1]

    # Start executing the action
    for i in range(0, request.order):
        if not rclpy.ok():
            return result

        # Sleep for one second, while constantly checking goal_handle activity
        start = time.time()
        while rclpy.ok():
            if time.time() - start >= 1:
                break

            # If goal is flagged as no longer active then stop executing
            if not goal_handle.is_active:
                goal_handle.abort()
                return result

            if goal_handle.is_cancel_requested:
                time.sleep(cancel_delay)
                if on_cancel == "succeed":
                    result.sequence = feedback_msg.sequence
                    goal_handle.succeed()
                elif on_cancel == "abort":
                    goal_handle.abort()
                else:
                    goal_handle.canceled()
                return result
            time.sleep(1 / 100)

        # For first iteration we just want to sleep
        if i == 0:
            continue

        # Update Fibonacci sequence
        feedback_msg.sequence.append(feedback_msg.sequence[i] + feedback_msg.sequence[i - 1])

        # Publish the feedback
        goal_handle.publish_feedback(feedback_msg)

    # Populate result message
    result.sequence = feedback_msg.sequence
    goal_handle.succeed()
    return result


def create_add_two_ints_service(node: Node, service_name: str) -> Service:
    """Creates a AddTwoInts service."""

    def service_callback(req: AddTwoInts.Request, result: AddTwoInts.Response) -> AddTwoInts.Response:
        """Service to add two ints.

        Execution time is determined by the sum.
        """
        result.sum = req.a + req.b
        time.sleep(result.sum)
        return result

    return node.create_service(
        AddTwoInts, f"/{service_name}", callback=service_callback, callback_group=MutuallyExclusiveCallbackGroup()
    )
