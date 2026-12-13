# 8. 강풍 turn_climb 개선 (45번)

- `final_validation_pq3.md`: §4-5 상승률 제한 다단계 대체
- `결과_대체진입비교.txt`: 뒷바람·측풍·135°·맞바람 air:9 비교 (대체 대상 14회)
- `결과_상승률제한.txt`: V_z ≤ 1.5 / 1.0 다단계 결과와 288회 전체 성능
- `offline_campaign.py`: `--plan-alt` 여러 단계 + `@vz` 상승률 제한
- `capstone_qna.md`: Q48까지, `progress.md`: 진행 1~45번

임무 기본값: --plan-heading 180 --plan-speed air:7 --plan-alt 180 air:7@vz1.5 --plan-alt 135 air:7 --plan-alt 0 auto:1.4
결과: 288/288 투하, 박스 286, 95% 상한 0.156 m, turn_climb σ 0.164 m
