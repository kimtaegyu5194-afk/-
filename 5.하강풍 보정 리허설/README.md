# 5. 하강풍 보정 리허설 (42번)

- `downwash_pq10.md`: §4-1 보정 리허설 (민감도, 2단계 보정, 결과)
- `field_measurement_plan_c2.md`: PQ3 보정 순서 추가 (β 맞바람 → k 제자리)
- `dw_rehearsal.txt`: 리허설 결과 표 (340회)
- `capstone_qna.md`: Q45까지
- `progress.md`: 진행 1~42번

핵심: 맞바람 통과는 하강풍 영향 0 → β만 측정, 제자리 투하로 k 측정. 이 순서면 k 오차 RMS ≤ 0.05 (허용 0.07).
분석 명령: python3 ccrp_team/tools/field_analysis.py 기록.jsonl --scenario ccrp_team/field/scenario_pq3.json
