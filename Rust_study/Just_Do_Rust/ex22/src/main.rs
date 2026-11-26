trait Car {
    fn drive(&self);
}

struct Truck {}

impl Car for Truck {
    fn drive(&self) {println!("Truck is driven");}
}



struct SUV {}

impl Car for SUV {
    fn drive(&self) {println!("SUV is driven");}
}


struct Sedan {}

impl Car for Sedan {
    fn drive(&self) {println!("Sedan is driven");}
}


trait ExTrait {
    type TypeNoDefault;  //공통으로 사용할 수 있는 타입 정의. 구현 측에서 타입 지정해야 함

    const CONST_DEFAULT: i32 = 100;  //상수값 정의. 구현하는 측에서 재할당할 수 있음
    const CONST_NO_DEFAULT: i32;  //상수 정의만 수행. 구현하는 측에서 값 할당해야 함

    fn method_default(&self) {
        println!("default method");
    }  //함수의 본체까지 정의. 구현 측에서 다시 구현할 수 있음
    fn method_without_default(&self);  //공통 메서드 정의. 구현하는 측에서 함수 바디 구현해야 함    
}

struct ExStruct {}

impl ExTrait for ExStruct {
    type TypeNoDefault = f64;  //타입 지정 

    const CONST_DEFAULT: i32 = 101;  //값 재할당
    const CONST_NO_DEFAULT: i32 = 102; //값 할당       

    fn method_default(&self) {  //메서드 다시 구현
        println!("method is re-implemented.");
    }

    fn method_without_default(&self) {  //메서드 구현
        println!("method_without_default is implemented.");
    }   
}



fn main() {

    let car1 = SUV{};
    car1.drive();

    let car2 = Truck{};
    car2.drive();

    let car3 = Sedan{};
    car3.drive();

    let s = ExStruct {};
    let a:<ExStruct as ExTrait>::TypeNoDefault = 1.0;
    println!("a={}",a); //a=1

    println!("CONST_DEFAULT={}",ExStruct::CONST_DEFAULT); //CONST_DEFAULT=101
    println!("CONST_NO_DEFAULT={}", ExStruct::CONST_NO_DEFAULT); //CONST_NO_DEFAULT=102

    s.method_default();  //method is re-implemented.
    s.method_without_default(); //method_without_default is implemented.
}
