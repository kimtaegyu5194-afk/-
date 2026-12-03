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

공통 조건: σ_p = 0.05 m, σ_v = 0.03 m/s, **σ_a = 0.5 m/s²** (원시 IMU 수준), 바람 오차 없음.
오프라인 하네스이고 표본이 자세당 6회라서 경향 확인용이에요.

### 6.1 직선·상승 계열 (straight, diagonal, climb, pitch_up: 24회)

| 예측기 | 추종 오차 | 투하율 | 투하 시 명중률 | truth 중앙 r |
|---|---|---|---|---|
| measured (필터 없음) | 없음 | 0% | – | – |
| measured + 저역통과 τ_f = 0.3 s | 5% + 0.1 s | 23/24 | 100% | 0.05~0.08 m |
| **setpoint** | 5% + 0.1 s | **24/24** | **100%** | 0.05~0.08 m |
| setpoint_corrected (τ_c = 0.5 s) | 5% + 0.1 s | 23/24 | 100% | 0.05~0.09 m |

→ 직선·상승 계열은 기동 중 선회율이 0이라 율 오차의 영향을 받지 않아요. setpoint가 노이즈를 완전히 제거해요.

### 6.2 선회 계열 (turn, turn_climb: 12회)

| 예측기 | 추종 오차 | 투하율 | 투하 시 명중률 |
|---|---|---|---|
| measured (필터 없음) | 없음 | 0/12 | – |
| measured + 저역통과 τ_f = 0.3 s | 없음 | 9/12 | 100% |
| **setpoint** | **없음** | **12/12** | **100%** |
| measured + 저역통과 τ_f = 0.3 s | 5% + 0.1 s | 1/12 | 100% |
| setpoint | 5% + 0.1 s | 0/12 | – |
| setpoint_corrected | 5% + 0.1 s | 0/12 | – |
| setpoint_corrected | 5%만 (지연 없음) | 4/12 | 100% |
| **oracle (참값을 완벽히 앎)** | 5% + 0.1 s | **3/12** | 100% (횡 오차 0.2~0.37 m) |

### 6.3 해석

1. **노이즈 문제는 setpoint로 해결돼요.** 명령이 정확하면 선회 계열도 투하율 100%, 명중률 100%예요. 필터 방식(9/12)보다 확실히 나아요.
2. **추종 오차가 있으면 선회 투하가 실패해요. 하지만 원인은 예측기가 아니에요.** 참값 궤적을 완벽히 아는 oracle조차 12회 중 3회만 투하했어요. 실제 선회 궤적에서는 예측 착지점(IP) 곡선이 **그물을 지나가지 않아요.** 투하 타이밍(진행방향)을 아무리 맞춰도 횡방향 오차가 남는 **기하학적 불가능** 상태예요.
3. 횡방향 오차의 크기는 누적된 선회각 오차로 설명돼요.
   - 선회각 오차: Δψ = ε·ψ̇_c·T_turn
   - 횡방향 IP 오차: Δy ≈ Δψ·(V·t_f) + (선회 중 위치 편차)
   - 예: ε = 5%, ψ̇_c = 0.35 rad/s, T_turn = 3 s → Δψ ≈ 0.05 rad. V = 14 m/s, t_f = 3 s → Δy ≈ 2 m. 그물 반폭 0.4 m를 크게 넘어요.

## 7. 한계와 다음 단계

- **추종 오차 모델이 비관적이에요.** 여기서는 율 자체가 5% 틀려서 선회각 오차가 시간에 따라 계속 쌓여요. 실제 PX4가 **위치·속도 궤적 setpoint**를 추종하면 위치 제어기가 누적 오차를 되잡아서, 오차가 한정된 크기(대략 0.1~0.3 m)에 머물 가능성이 커요. 그래서 다음 단계는 **PX4 SITL 로그로 실제 추종 오차 크기를 측정**하는 거예요.
- **선회 투하에는 횡방향 유도가 필요해요.** CCRP는 "언제 놓을지"만 정해요. 선회 중에는 IP 곡선이 목표를 지나도록 선회율이나 경로를 실시간으로 조정해야 해요. 예: 횡방향 IP 오차 e_y에 비례해 선회율을 보정하는 ψ̇_cmd = ψ̇_c + K·e_y.
- 표본이 자세당 6회라서 경향 확인용이에요. 최종 비교는 자세당 50회 이상으로 다시 돌려야 해요.
- 그 밖의 과제: 낙하시간 제한(바람 오차 × t_f 억제), Gazebo 랩에 truth 모드와 가속도 노이즈 추가.
