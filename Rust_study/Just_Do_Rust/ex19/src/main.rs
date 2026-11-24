#[derive(Debug)]
struct Student {
    name: String,
    point: i32,
    grade: u32,
}

fn main() {
    let s1 = Student {
        name: "Jeff".to_owned(),
        point: 80,
        grade: 1,
    };

    let s2 = Student {
        name: "Kim".to_owned(),
        ..s1

        // ..Default::default()일 경우 뒤에 나오는 값들은 디폴트 값으로 지정된다.
    };

    println!("{:?}", s2);
    // println!("{:?}", s1); // -> 에러 발생 : 소유권이 s1에서 s2로 넘어왔기 때문이다.
    println!("{}", s1.name); // s1.name은 소유권 이전 X -> 정상 출력.
}
