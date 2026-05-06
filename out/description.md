# Описание базы данных

**Общее назначение**  
База данных представляет собой типичную схему системы онлайн‑торговли (e‑commerce).  
Она хранит каталоги товаров, информацию о клиентах и их географии, заказы и детали заказов (позиции). На её основе можно вести аналитический учёт продаж, управлять запасами и анализировать поведение покупателей по регионам.

**Таблицы и их смысл**

| Таблица | Что хранит | Ключевые поля | Связи |
|---------|------------|---------------|-------|
| **categories** | Категории товаров (например, «Электроника», «Одежда») | `category_id` – PK, `name` – уникальное | Связана с `products` (один‑ко‑многим) |
| **regions** | Географические регионы (город + страна) | `region_id` – PK, `name` – уникальное | Связана с `customers` (один‑ко‑многим) |
| **customers** | Данные о покупателях: ФИО, e‑mail, регион, дата регистрации | `customer_id` – PK, `email` – уникальное, `region_id` – FK | FK → `regions`; FK → `orders` (один‑ко‑многим) |
| **products** | Товары каталога: название, цена, наличие, категория | `product_id` – PK, `category_id` – FK | FK → `categories`; FK → `order_items` (один‑ко‑многим) |
| **orders** | Заказы клиентов: дата, статус | `order_id` – PK, `customer_id` – FK | FK → `customers`; FK → `order_items` (один‑ко‑многим) |
| **order_items** | Позиции заказа: какой товар, количество, цена на момент покупки | `order_item_id` – PK, `order_id` – FK, `product_id` – FK | FK → `orders`; FK → `products` |

**Особенности и бизнес‑правила**

* `categories.name`, `regions.name` и `customers.email` – уникальны.  
* В `orders.status` допускаются только четыре значения: `new`, `paid`, `shipped`, `cancelled`.  
* В `order_items` количество (`quantity`) должно быть > 0, а цена (`unit_price`) не может быть отрицательной.  
* При удалении заказа (`orders`) все связанные позиции (`order_items`) удаляются каскадно (`ON DELETE CASCADE`).  
* Поле `products.in_stock` хранит текущий остаток на складе; при оформлении заказа его следует уменьшать (логика не реализована в схеме, но подразумевается).  

**Примеры аналитических вопросов, которые можно решить**

1. **Объём продаж по категориям и регионам** – сколько выручки принесла каждая категория товаров в каждом регионе за выбранный период.  
2. **Коэффициент конверсии статусов заказов** – какой процент новых заказов переходит в статус `paid` и далее в `shipped`, а сколько отменяется.  
3. **Оценка запасов** – какие товары находятся на границе минимального остатка (`in_stock` < 10) и требуют пополнения, учитывая прогнозируемый спрос на основе исторических продаж.

# Визуальная схема (Mermaid)
```mermaid
erDiagram
    categories ||--o{ products : "has"
    regions ||--o{ customers : "located in"
    customers ||--o{ orders : "places"
    orders ||--o{ order_items : "contains"
    products ||--o{ order_items : "included in"

    categories {
        integer category_id PK
        varchar name UK
        text description
    }
    regions {
        integer region_id PK
        varchar name UK
        varchar country
    }
    customers {
        integer customer_id PK
        varchar full_name
        varchar email UK
        integer region_id FK
        timestamp created_at
    }
    products {
        integer product_id PK
        varchar name
        integer category_id FK
        numeric price
        integer in_stock
    }
    orders {
        integer order_id PK
        integer customer_id FK
        date order_date
        varchar status
    }
    order_items {
        integer order_item_id PK
        integer order_id FK
        integer product_id FK
        integer quantity
        numeric unit_price
    }
```