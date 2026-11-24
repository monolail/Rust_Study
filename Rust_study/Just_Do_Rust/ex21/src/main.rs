fn main(){
    // let Ok((q, r)) = divmod(10,3) else { todo!() };
    // println!("(quotient, remainder)={:?}",(q,r));  //(3, 1)

    match divmod(10,0) {
        Ok((q,r)) => println!("(quotient, remainder)={:?}",(q,r)),
        Err(e) => println!("Error: {}",e), // panic에 대한 이유를 출력.
    }   
}

// // return (n/d, n%d) -> 10,0을 대입시 panic발생
// fn divmod(n:i32, d:i32) -> (i32, i32) {
//     (n/d, n%d)
// }

fn divmod(n:i32, d:i32) -> Result<(i32, i32), String> {
    if d==0 {
        Err("can't divide by zero".to_owned())
    }else {        
        Ok((n/d, n%d))
    }    
}