struct Point {
    x:i32, y:i32
}

trait MyOp {
    type Output;
    fn add(&self, rhs:&Self) -> Self::Output; 
    fn sub(&self, rhs:&Self) -> Self::Output;   
}

impl MyOp for Point {
    type Output = Self;

    fn add(&self, rhs:&Self) -> Self::Output {
        Self {
            x: self.x + rhs.x,
            y: self.y + rhs.y,
        }
    }

    fn sub(&self, rhs:&Self) -> Self::Output {
        Self {
            x: self.x - rhs.x,
            y: self.y - rhs.y,
        }
    }
}

fn main() {
    let p1 = Point { x:2, y:3 };  let p2 = Point { x:4, y:5 };

    let p3 = p1.add(&p2);    
    let p4 = p1.sub(&p2);
    println!("addition=({},{})",p3.x, p3.y);      //addition=(6,8)
    println!("subtraction=({},{})",p4.x, p4.y);   //subtraction=(-2,-2)
}
