#!/usr/bin/env python3
"""ppo_cfg.py -- PPO configuration for the eRoBo insertion task (rsl_rl).

    NOT RUNNABLE OUTSIDE ISAAC LAB.
        ./isaaclab.sh -p scripts/reinforcement_learning/rsl_rl/train.py \
            --task Erobo-Insertion-v0 --num_envs 4096 --headless

Values follow the Isaac Lab Factory/IndustReal contact-rich defaults rather than
locomotion defaults -- insertion needs shorter rollouts, a smaller learning rate
and tighter clipping, because the reward landscape near contact is much less
forgiving than a walking gait's.
"""
try:
    from isaaclab.utils import configclass
    from isaaclab_rl.rsl_rl import (RslRlOnPolicyRunnerCfg, RslRlPpoActorCriticCfg,
                                    RslRlPpoAlgorithmCfg)
    ISAACLAB = True
except ImportError:
    ISAACLAB = False

    def configclass(c):
        return c

    class RslRlOnPolicyRunnerCfg:  # type: ignore
        pass


@configclass
class EroboInsertionPPOCfg(RslRlOnPolicyRunnerCfg):
    num_steps_per_env = 128           # short rollouts: contact events are local in time
    max_iterations = 3000
    save_interval = 100
    experiment_name = "erobo_insertion"
    empirical_normalization = True    # obs scales differ by orders of magnitude (rad vs N)

    if ISAACLAB:
        policy = RslRlPpoActorCriticCfg(
            init_noise_std=0.6,           # lower than locomotion: precision task
            actor_hidden_dims=[256, 128, 64],
            critic_hidden_dims=[256, 128, 64],
            activation="elu",
        )
        algorithm = RslRlPpoAlgorithmCfg(
            value_loss_coef=1.0,
            use_clipped_value_loss=True,
            clip_param=0.15,              # tighter than the 0.2 default
            entropy_coef=0.004,
            num_learning_epochs=8,
            num_mini_batches=4,
            learning_rate=3.0e-4,
            schedule="adaptive",
            gamma=0.995,                  # long horizon: success comes at the end
            lam=0.95,
            desired_kl=0.012,
            max_grad_norm=1.0,
        )


EXPORT_NOTE = """
After training, export for deployment:

    import torch
    policy = runner.get_inference_policy(device="cpu")
    traced = torch.jit.trace(policy, torch.zeros(1, 31))
    traced.save("runs/insert.pt")

then run it against the real control plane through the guarded bridge:

    python3 policy/policy_bridge.py --policy torchscript --model runs/insert.pt --rate 50

The bridge clamps to the SAME bounds used in training, so the policy meets no
authority in the cell that it did not have in simulation.
"""

if __name__ == "__main__":
    print("Erobo-Insertion PPO config (isaaclab available: %s)" % ISAACLAB)
    print(EXPORT_NOTE)
