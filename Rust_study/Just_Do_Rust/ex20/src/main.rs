use std::collections::HashMap;

enum Gender {
    Male {name:String, is_military:bool},
    Female {name:String}
}

fn main() {
    let gap = get_customer(10);
    
    match gap {
        Gender::Male{name:n, is_military:b}  => println!("{},{}",n,b),
        Gender::Female{name:n} => println!("{}",n),
    }


    let map = HashMap::from([
       ("Jeff", 80), ("Alice", 100), 
    ]);


    // let name = "Jeff";
    // let point = map.get(name).unwrap();
    // println!("{}'s point = {}", name, point);
    let name = "Jeff";
    match map.get(name) {
        Some(point) => println!("{}'s point = {}", name, point),
        None => println!("There is no name of {}",name),
    }

    let name = "Jeff";
    if let Some(point) = map.get(name) {
        println!("{}'s point = {}", name, point);
    } else {
        println!("There is no name of {}",name);
    } 
}

fn get_customer(id:i32) -> Gender {    
    if id % 2 == 0 {return Gender::Male{name:"Jeff".to_owned(), is_military:true};}
    return Gender::Female{name:"ACE".to_owned()}; 
}