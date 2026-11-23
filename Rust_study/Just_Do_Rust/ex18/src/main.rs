struct Point (i32,i32);

struct Point2{
    x : i32, y : i32,
}

impl Point2 {
    fn new(x:i32, y:i32) -> Point2{  //연관 함수
        Point2 {x:x, y:y}
    }

    fn distance(&self, p:&Point2) -> f64{  //메서드
        (((p.x-self.x).pow(2) + (p.y-self.y).pow(2)) as f64).sqrt()
    }
}


fn main() {
    let p1 = Point(1,2);
    let p2 = Point(4,6);
    let dist = cal_distance(&p1,&p2);

    println!("{}", dist);

    let p3 = Point2::new(0,0);    let p4 = Point2::new(3,4); 

    println!("{}", p3.distance(&p4));
    
}

fn cal_distance(p1:&Point, p2:&Point) -> f64 {    
    (((p2.0-p1.0).pow(2) + (p2.1-p1.1).pow(2)) as f64).sqrt() 
}
