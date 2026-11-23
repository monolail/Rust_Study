struct Student {
    name : String,
    point : i32
}

// #[derive(Default)]를 사용한 필드값 지정
#[derive(Default)]
struct freshman {
    age: u32,
    name: String,
    is_male: bool,
}


fn main() {
    let s1 = Student {
        name : "Jeff".to_owned(),
        point : 80, 
    };

    println!("name={}, point={}", s1.name, s1.point);

    let mut s2 = Student {
        name  : "Jeff".to_owned(),
        point : 80,
    };

    s2.point = 100;

    println!("name={}, point={}", s2.name, s2.point);

    let s3 = make_student("Jeff".to_owned(),120);
    println!("name={}, point={}", s3.name, s3.point);


    let f1 : freshman= Default::default();

    println!("age={}, name='{}', is_male={}", f1.age, f1.name, f1.is_male);

}

fn make_student(name:String, point:i32) -> Student {
    Student {
        name: name, // 그냥 name
        point: point, // 그냥 point라고 지정해도 동일한 효과. -> 권장하진 않음.
    }
}
