# ex22: 트레이트(Trait) 기초 및 고급 구성 요소

## 1. 개요
공통 동작을 정의하는 트레이트(Trait)의 기본 사용법과 연관 타입(Associated Type), 연관 상수(Associated Constant), 기본 메서드 구현 및 오버라이딩을 학습하는 실습입니다.

## 2. 주요 학습 내용
- 트레이트 정의와 구현: `trait Car`를 선언하고 각 구조체(`Truck`, `SUV`, `Sedan`)에서 `drive()` 메서드를 구현합니다.
- 연관 타입 (Associated Type): 트레이트 내에 `type TypeNoDefault;`를 선언하여 구현체에서 구체적인 타입(예: `f64`)을 결정하도록 합니다.
- 연관 상수: 기본값이 정의된 상수(`CONST_DEFAULT`)와 구현체에서 반드시 정의해야 하는 상수(`CONST_NO_DEFAULT`)를 다룹니다.
- 기본 메서드와 오버라이딩: 트레이트에 기본 구현이 포함된 메서드를 정의하고, 필요 시 구현체에서 이를 재정의(오버라이딩)할 수 있습니다.

## 3. 실행 방법
```bash
cargo run
```
