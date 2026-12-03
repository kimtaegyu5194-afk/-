# setpoint 기반 기체 궤적 예측기

> 파일: `ccrp_team/tools/offline_campaign.py`의 `SetpointPredictor`, `measured_rates`, `apply_tracking_error`
> 목적: 관측 가속도 노이즈 때문에 CCRP가 투하를 보류하는 문제(실기 위험)를 해결

---

## 1. 문제

팀 CCRP의 기본 예측기 `coordinated_rates`는 관측 속도 v와 가속도 a로 선회율·피치율을 추정해요.

- 선회율: ψ̇ = (v_x·a_y − v_y·a_x) / |v_h|²
- 피치율: θ̇ = (a_z − v_z·(v·a)/|v|²) / |v_h|

실기에서 a는 IMU 진동 때문에 노이즈가 커요(σ_a ≈ 0.2~1 m/s²). 노이즈 낀 a로 궤적을 외삽하면 예측 착지점(IP)이 그물 옆으로 벗어나서 `cross_track` 판정으로 투하가 보류돼요.

| σ_a [m/s²] | 투하율 |
|---|---|
| 0 | 100% |
| 0.05 | 97% |
| 0.2 | 31% |
| 0.5 | **0%** |
| 0.5 + 저역통과 τ_f = 0.3 s | 89% (남은 보류는 선회 계열: 필터 지연 때문) |

저역통과 필터로 노이즈는 줄일 수 있지만, 선회에 진입하는 순간 a가 계단처럼 바뀌는 걸 필터가 τ_f만큼 늦게 따라가요. 그 사이 선회율을 실제보다 작게 추정하게 돼요.

---

## 2. 아이디어: 드론은 자기가 할 기동을 이미 안다

PX4는 `trajectory_setpoint`(또는 미션·오프보드 명령)로 기동을 **명령**해요. 그래서 측정한 a로 기동을 역추정하는 대신, **명령된 기동을 예측 입력으로 쓰면** 노이즈와 지연이 둘 다 사라져요.

다만 실제 기체가 명령을 완벽히 따라가지는 못해요(추종 오차). 그래서 두 가지 버전을 만들었어요.

| 예측기 | 입력 | 장점 | 약점 |
|---|---|---|---|
| `measured` (기존) | 관측 a → ψ̇, θ̇ 추정 | 명령 정보가 필요 없음 | a 노이즈에 취약 |
| `setpoint` | 명령 ψ̇_c, θ̇_c, 시작·종료 시각 | 노이즈 0, 지연 0 | 추종 오차를 모름 |
| `setpoint_corrected` | 명령 + 측정 잔차 보정 | 노이즈 억제 + 추종 오차 보정 | 잔차 필터 τ_c 튜닝 필요 |

---

## 3. 수식

### 3.1 명령 스케줄

명령 기동은 t_on부터 duration T_d 동안 일정 율 (ψ̇_c, θ̇_c)로 진행돼요. 관측 시각 t에서:

- 시작까지 남은 시간: t_delay = max(0, t_on − t)
- 남은 기동 시간: T_rem = t_off − max(t, t_on), 여기서 t_off = t_on + T_d
- t ≥ t_off이면 → 등속 직선 (a = 0)
- 그 외에는 → `ManeuverCarrier(관측 상태, ψ̇, θ̇, T_rem, horizon, t_delay)`

### 3.2 잔차 보정 (`setpoint_corrected`)

명령을 사전정보로 두고, 측정값과의 차이(잔차)만 걸러서 더해요.

- 잔차: r_k = ψ̇_meas,k − ψ̇_cmd(t_k)
- 필터: r̂_k = r̂_(k−1) + α·(r_k − r̂_(k−1)), α = 1 − e^(−Δt/τ_c)
- 예측에 쓰는 율: ψ̇_pred = ψ̇_cmd(t) + r̂_k (피치도 같은 방식)

**핵심:** 기동이 시작되는 순간의 계단 변화는 ψ̇_cmd가 이미 반영하고 있어요. 그래서 필터는 천천히 변하는 추종 오차만 따라가면 되고, **필터 지연이 예측에 들어가지 않아요.**

잔차 노이즈 크기는 대략 이래요.
- 측정 율 노이즈: σ_ψ̇ ≈ σ_a / |v_h|
- 필터 후 노이즈: σ_r̂ ≈ σ_ψ̇·√(Δt / 2τ_c)
- 예: σ_a = 0.5 m/s², |v_h| = 10 m/s, Δt = 0.05 s, τ_c = 0.5 s → σ_r̂ ≈ 0.05 × 0.22 ≈ 0.011 rad/s

### 3.3 추종 오차 모델 (참값 쪽)

setpoint 예측기가 공정하게 평가받도록, 실제 기동은 명령과 다르게 만들어요.

- 율 스케일 오차: ψ̇_true = ψ̇_c·(1 + ε_ψ), θ̇_true = θ̇_c·(1 + ε_θ), ε ~ N(0, σ_rel²)
- 기동 시작 지연: t_on,true = t_on + Δt_lag

이 오차가 착지점에 주는 영향은 대략 이래요.
- 속도 방향 오차: δv ≈ V·(ε·ψ̇_c)·t_go
- 착지 오차: δx ≈ δv·t_f
- 예: V = 14 m/s, ψ̇_c = 0.35 rad/s, ε = 5%, t_go = 0.2 s, t_f = 4 s → δv ≈ 0.05 m/s → δx ≈ 0.2 m

---

## 4. 코드 구조

```python
def measured_rates(state, a):
    # ccrp.motion.forecast 와 같은 식으로 ψ̇, θ̇ [rad/s] 계산
    ...

class SetpointPredictor:
    def __init__(self, t_on, duration, yaw_rate, pitch_rate, correction_tau=0.0): ...
    def command_at(self, t):            # t 시각의 명령 율 (기동 구간 밖이면 0)
    def __call__(self, observation, horizon):
        # 1) correction_tau > 0 이면 잔차 r = 측정 율 − 명령 율 을 EMA 로 갱신
        # 2) t >= t_off 이면 KinematicCarrier(a = 0)
        # 3) 그 외에는 ManeuverCarrier(관측 상태, 명령 율 + 잔차, 남은 시간, horizon, 시작 지연)

def apply_tracking_error(case, rng, rate_error_rel, onset_lag):
    # 참값 기동의 율에 (1 + ε) 를 곱하고, start_delay 에 onset_lag 를 더함
```

**팀 코드와 연결하는 방법:** `Controller(..., carrier_factory=SetpointPredictor(...))`처럼 넘기면 돼요. `carrier_factory(observation, horizon)` 인터페이스를 그대로 따르기 때문에 **팀 CCRP 코어는 수정할 필요가 없어요.**

**실기(PX4) 연결 시:** 명령 (t_on, T_d, ψ̇_c, θ̇_c)를 미션 계획이나 오프보드 노드에서 같이 넘겨주면 돼요. 또는 `trajectory_setpoint`의 가속도·yawspeed 필드를 매 주기 읽어서 같은 방식으로 쓸 수 있어요.

---

## 5. 실행 방법

```bash
cd ccrp_team
```

공통 조건: 관측 노이즈 σ_p = 0.05 m, σ_v = 0.03 m/s, σ_a = 0.5 m/s², 율 오차 5%, 시작 지연 0.1 s

```bash
python3 tools/offline_campaign.py --trials 36 --seed 11 --position-sigma 0.05 --velocity-sigma 0.03 --accel-sigma 0.5 --rate-error-rel 0.05 --onset-lag 0.1 --predictor measured --accel-filter-tau 0.3 --out runs/sp_meas_lpf
```

```bash
python3 tools/offline_campaign.py --trials 36 --seed 11 --position-sigma 0.05 --velocity-sigma 0.03 --accel-sigma 0.5 --rate-error-rel 0.05 --onset-lag 0.1 --predictor setpoint --out runs/sp_setpoint
```

```bash
python3 tools/offline_campaign.py --trials 36 --seed 11 --position-sigma 0.05 --velocity-sigma 0.03 --accel-sigma 0.5 --rate-error-rel 0.05 --onset-lag 0.1 --predictor setpoint_corrected --correction-tau 0.5 --out runs/sp_corr
```

| 옵션 | 의미 |
|---|---|
| `--predictor` | `measured` / `setpoint` / `setpoint_corrected` |
| `--correction-tau` | 잔차 필터 시상수 τ_c [s] |
| `--rate-error-rel` | 율 상대오차 σ_rel |
| `--onset-lag` | 실제 기동 시작 지연 Δt_lag [s] |
| `--accel-sigma`, `--accel-bias-sigma`, `--accel-filter-tau` | 관측 가속도 노이즈, 바이어스, 저역통과 시상수 |

---

## 6. 실험 결과

(실험 진행 중. 세 예측기의 자세별 투하율, 명중률, 오차 반지름 r을 비교한 표를 여기에 추가할 예정이에요.)

## 7. 한계와 다음 단계

- 참값 기동은 아직 스크립트로 만든 일정 율 기동이에요. 실제 PX4 추종 응답(1차 지연, 오버슈트)을 반영하려면 SITL 로그로 검증해야 해요.
- 표본이 자세당 6회라서 경향 확인용이에요. 최종 비교는 자세당 50회 이상으로 다시 돌려야 해요.
- 다음 과제: 낙하시간 제한(바람 오차 × t_f 억제), Gazebo 랩에 truth 모드와 가속도 노이즈 추가.
