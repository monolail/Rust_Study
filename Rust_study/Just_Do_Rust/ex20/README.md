# ex20: 데이터가 있는 열거형(Enum)과 Option 패턴 매칭

## 1. 개요
구조체 형태의 필드를 가지는 열거형(Enum)의 정의 및 패턴 매칭, 그리고 `HashMap::get`의 반환값인 `Option` 타입을 안전하게 처리하는 방식을 학습하는 실습입니다.

## 2. 주요 학습 내용
- 구조체 형태의 열거형: `Male { name: String, is_military: bool }`처럼 각 배리언트에 이름 있는 필드를 정의합니다.
- 열거형 매칭: `match` 구문을 사용하여 배리언트별 내부 필드를 구조분해(destructuring)하여 다룹니다.
- `Option` 처리: `None` 가능성이 있는 `HashMap::get()` 결과를 `match` 및 `if let Some` 구문으로 안전하게 분기 처리합니다.

## 3. 실행 방법
```bash
cargo run
```
