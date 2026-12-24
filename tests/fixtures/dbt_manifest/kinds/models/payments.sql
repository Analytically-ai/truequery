{{ config(alias='payment_lines', schema='finance') }}
select * from {{ source('raw', 'payments') }}
