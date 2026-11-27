output "vpc_id" {
  value = aws_vpc.main.id
}

output "public_subnet_ids" {
  value = aws_subnet.public[*].id
}

output "private_subnet_ids" {
  value = aws_subnet.private[*].id
}

output "bucket_uploads_name" {
  value = aws_s3_bucket.uploads.id
}

output "bucket_uploads_arn" {
  value = aws_s3_bucket.uploads.arn
}

output "database_orders_address" {
  value = aws_db_instance.orders.address
}

output "database_orders_port" {
  value = aws_db_instance.orders.port
}

output "database_orders_secret_arn" {
  value = aws_db_instance.orders.master_user_secret[0].secret_arn
}
