#!/usr/bin/env python3
"""erobo_insertion_env.py -- Isaac Lab peg-insertion environment for the eRoBo 10.

    NOT RUNNABLE OUTSIDE ISAAC LAB (needs isaaclab + a CUDA GPU).
        ./isaaclab.sh -p sim/isaac_lab/train.py --task Erobo-Insertion-v0 --num_envs 4096

WHY INSERTION
    It is the canonical "hard to script, tractable for RL" industrial task: hard
    because tolerance stack-up defeats a fixed trajectory, tractable because the
    reward is dense and the state is low-dimensional. It reuses the contact
    detection already on this platform as an observation, needs no dexterous hand,
    and there is a published baseline (IndustReal: 83-99% zero-shot over 600
    trials) to compare against instead of grading our own homework.

DESIGN NOTES THAT MATTER FOR TRANSFER

  ACTION SPACE = delta TCP pose, not joint torque.
    The action must be something the real 1 kHz layer can consume. Delta TCP pose
    at 20-60 Hz is exactly what erm/policy_rt.hpp accepts, and the SAME per-axis
    clamp (2 mm / 2 deg) is applied here so the policy never learns authority it
    will not have on hardware. A policy trained on unbounded joint torques cannot
    be deployed through the guard at all.

  IMPEDANCE, NOT POSITION CONTROL.
    Actions set the equilibrium of a Cartesian impedance law with stiff lateral /
    compliant axial gains -- identical to erm/impedance.hpp. This is the single
    biggest reason IndustReal-class results transfer: the controller absorbs the
    contact instead of fighting it, so contact dynamics mismatch matters far less.

  ACTION LATENCY IS RANDOMISED.
    The most commonly forgotten randomisation, and this platform definitely has
    latency: EtherCAT cycle time, DC sync offset, the 1 ms measured-state delay in
    the impedance law, plus policy scheduling jitter. A policy trained at zero
    delay learns a controller for a robot that does not exist.

  SDF REWARD + SAMPLING CURRICULUM (IndustReal).
    Distance-to-goal via a signed distance function on the peg/hole geometry gives
    a dense, geometry-aware gradient that survives contact; the curriculum starts
    with loose clearance and tightens it as success rate rises.
"""
from __future__ import annotations

import math

try:
    import torch
    from isaaclab.assets import ArticulationCfg, RigidObjectCfg
    from isaaclab.envs import DirectRLEnv, DirectRLEnvCfg
    from isaaclab.scene import InteractiveSceneCfg
    from isaaclab.sim import SimulationCfg
    from isaaclab.utils import configclass
    ISAACLAB = True
except ImportError:                       # allow import (and --describe) without Isaac
    ISAACLAB = False

    def configclass(c):
        return c

    class DirectRLEnv:  # type: ignore
        pass

    class DirectRLEnvCfg:  # type: ignore
        pass


# --------------------------------------------------------------------------
# Kept in lockstep with the real robot. Any divergence here is a silent
# sim-to-real bug, so these mirror erm/erobo10_dh.hpp and erm/impedance.hpp.
JOINT_LOWER = [-3.141593, -3.054326, -3.054326, -3.054326, -3.141593, -3.141593]
JOINT_UPPER = [3.141593, 3.054326, 3.054326, 3.054326, 3.141593, 3.141593]
EFFORT_MAX = [281.0, 281.0, 140.0, 51.0, 51.0, 51.0]

# MUST equal policy_rt.hpp defaultMaxStep() and policy_bridge.py DEFAULT_MAX_STEP.
MAX_STEP = [0.002, 0.002, 0.002, 0.0349, 0.0349, 0.0349]

# Insertion-shaped impedance: stiff lateral (keeps alignment), compliant axial
# (absorbs depth error). Same numbers the controller will run.
KX = [3000.0, 3000.0, 400.0, 80.0, 80.0, 80.0]
DX = [150.0, 150.0, 40.0, 10.0, 10.0, 10.0]

OBS_DIM = 31      # q(6) qd(6) tcp_rel_goal(3) tcp_quat(4) wrench(6) prev_action(6)
ACT_DIM = 6


@configclass
class EroboInsertionEnvCfg(DirectRLEnvCfg):
    """Peg-in-hole for the eRoBo 10."""
    decimation = 20                       # 1000 Hz sim / 20 = 50 Hz policy (matches the bridge)
    episode_length_s = 10.0
    action_space = ACT_DIM
    observation_space = OBS_DIM
    state_space = 0

    if ISAACLAB:
        sim: SimulationCfg = SimulationCfg(dt=1.0 / 1000.0, render_interval=20)
        scene: InteractiveSceneCfg = InteractiveSceneCfg(num_envs=4096, env_spacing=1.5)

    # ---- task geometry ----
    peg_diameter = 0.0159                 # 5/8 in
    hole_clearance_start = 0.0020         # curriculum start: 2.0 mm (loose)
    hole_clearance_final = 0.0002         # curriculum end:   0.2 mm (tight)
    insertion_depth = 0.025

    # ---- domain randomisation: the four that actually buy robustness ----
    dr_hole_pos_m = 0.005                 # 1. fixturing error the policy must absorb
    dr_hole_rot_rad = math.radians(2.0)
    dr_friction = (0.4, 1.2)              # 2. contact friction
    dr_mass_scale = (0.92, 1.08)          # 3. around the IDENTIFIED values (Phase 2)
    dr_action_latency_steps = (1, 5)      # 4. EtherCAT + DC sync + policy jitter

    # ---- reward weights (IndustReal-style) ----
    w_sdf = 1.0                           # dense distance-to-goal
    w_depth = 2.0                         # insertion progress
    w_force = -0.02                       # contact-force penalty (protects the hardware)
    w_smooth = -0.01                      # action smoothness -> gentler on the drives
    w_success = 10.0

    success_depth_frac = 0.9
    max_contact_force = 60.0              # N; above this the episode is a failure, not a lesson


class EroboInsertionEnv(DirectRLEnv):
    """Direct-workflow RL environment. Actions are bounded delta TCP poses applied
    to the equilibrium of a Cartesian impedance controller."""

    cfg: EroboInsertionEnvCfg

    def _setup_scene(self):
        raise NotImplementedError(
            "Populate from the Isaac Lab Factory/IndustReal peg-insertion env:\n"
            "  1. add the articulation from sim/isaac/erobo10.usd (validated by validate_fk.py)\n"
            "  2. add peg (attached to the TCP) and hole (fixed) rigid objects\n"
            "  3. clone across num_envs and filter collisions\n"
            "See isaaclab_tasks/direct/factory for the reference implementation.")

    # ---- the parts that are specific to THIS robot, spelled out ----
    def _pre_physics_step(self, actions: "torch.Tensor"):
        """Clamp exactly as the real RT guard does, then delay by the randomised
        latency. Training against un-delayed, unbounded actions is the single
        easiest way to produce a policy that cannot be deployed."""
        limit = torch.tensor(MAX_STEP, device=actions.device)
        self._action = torch.clamp(actions, -1.0, 1.0) * limit
        self._action_queue.append(self._action)
        delayed = self._action_queue.pop(0) if len(self._action_queue) > self._latency else \
            torch.zeros_like(self._action)
        # apply to the impedance equilibrium in the TOOL frame
        self._equilibrium = self._compose_tool_delta(self._equilibrium, delayed)

    def _apply_action(self):
        """Cartesian impedance -> joint torque. Mirrors erm/impedance.hpp so the
        plant the policy learns is the plant it will meet."""
        kx = torch.tensor(KX, device=self.device)
        dx = torch.tensor(DX, device=self.device)
        err = self._pose_error_tool(self._equilibrium)          # (N,6) in the TOOL frame
        vel = self._tcp_twist_tool()                            # (N,6)
        wrench_tool = kx * err - dx * vel
        wrench_base = self._tool_to_base(wrench_tool)
        tau = torch.einsum("nji,nj->ni", self._jacobian, wrench_base) + self._gravity_torque()
        eff = torch.tensor(EFFORT_MAX, device=self.device)
        self._robot.set_joint_effort_target(torch.clamp(tau, -0.6 * eff, 0.6 * eff))

    def _get_observations(self):
        obs = torch.cat([
            self._robot.data.joint_pos[:, :6],
            self._robot.data.joint_vel[:, :6],
            self._tcp_pos - self._hole_pos,        # relative: translation invariance
            self._tcp_quat,
            self._contact_wrench,                  # reuses the platform's contact estimate
            self._action,
        ], dim=-1)
        return {"policy": obs}

    def _get_rewards(self):
        c = self.cfg
        sdf = self._peg_hole_sdf()                              # dense, geometry-aware
        depth = self._insertion_depth()
        force = torch.linalg.norm(self._contact_wrench[:, :3], dim=-1)
        smooth = torch.linalg.norm(self._action - self._prev_action, dim=-1)
        success = (depth > c.success_depth_frac * c.insertion_depth).float()
        return (c.w_sdf * torch.exp(-sdf / 0.01)
                + c.w_depth * depth / c.insertion_depth
                + c.w_force * force
                + c.w_smooth * smooth
                + c.w_success * success)

    def _get_dones(self):
        depth = self._insertion_depth()
        force = torch.linalg.norm(self._contact_wrench[:, :3], dim=-1)
        success = depth > self.cfg.success_depth_frac * self.cfg.insertion_depth
        overload = force > self.cfg.max_contact_force
        timeout = self.episode_length_buf >= self.max_episode_length - 1
        return success | overload, timeout

    def _update_curriculum(self, success_rate: float):
        """Sampling curriculum: tighten clearance only as competence rises.
        Starting tight gives a reward signal the policy cannot climb."""
        c = self.cfg
        t = min(max((success_rate - 0.4) / 0.5, 0.0), 1.0)
        self._clearance = c.hole_clearance_start + t * (c.hole_clearance_final - c.hole_clearance_start)
        return self._clearance


def describe():
    """Print the contract so it can be checked against the deployment side without
    Isaac installed -- these numbers MUST match policy_rt.hpp and policy_bridge.py."""
    print("eRoBo insertion environment contract")
    print("  observation dim : %d  [q(6) qd(6) tcp_rel_goal(3) tcp_quat(4) wrench(6) prev_act(6)]" % OBS_DIM)
    print("  action dim      : %d  delta TCP pose in the TOOL frame" % ACT_DIM)
    print("  action bounds   : %s mm / %s deg"
          % ([round(v * 1000, 1) for v in MAX_STEP[:3]],
             [round(math.degrees(v), 1) for v in MAX_STEP[3:]]))
    print("  policy rate     : 50 Hz (decimation 20 at 1 kHz sim)")
    print("  impedance kx    : %s" % KX)
    print("  impedance dx    : %s" % DX)
    print("  randomisation   : hole pos +-5 mm, rot +-2 deg, friction 0.4-1.2,")
    print("                    mass 0.92-1.08x identified, action latency 1-5 steps")
    print("  isaaclab available: %s" % ISAACLAB)


if __name__ == "__main__":
    describe()
