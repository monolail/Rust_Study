struct Point {
    x:i32, y:i32
}

impl std::ops::Add for Point {
    type Output = Self;  //Self는 Point를 의미

    fn add(self, rhs: Self) -> Self::Output {
        Self {
            x: self.x + rhs.x,
            y: self.y + rhs.y,
        }
    }
}


impl std::ops::Sub for Point {
    type Output = Self;  //Self는 Point를 의미

    fn sub(self, rhs: Self) -> Self::Output {
        Self {
            x: self.x - rhs.x,
            y: self.y - rhs.y,
        }
    }
}

impl Clone for Point {
    fn clone(&self) -> Self {
        Self { x: self.x.clone(), y: self.y.clone() }
    }
}

fn main() {
    let p1 = Point { x:2, y:3 };    let p2 = Point { x:4, y:5 };

    let p3 = p1.clone() + p2.clone();    //Point끼리의 덧셈  
    println!("addition=({},{})",p3.x, p3.y);  

    let p4 = p1.clone() - p2.clone(); // Point끼리의 뺄셈
    println!("subtraction=({},{})",p4.x, p4.y);

}
