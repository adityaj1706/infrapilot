output "vpc_id" {
  value = aws_vpc.main.id
}

output "public_subnet_ids" {
  value = aws_subnet.public[*].id
}

output "private_subnet_ids" {
  value = aws_subnet.private[*].id
}

output "service_web_alb_dns_name" {
  value = aws_lb.web.dns_name
}

output "bucket_uploads_name" {
  value = aws_s3_bucket.uploads.id
}

output "bucket_uploads_arn" {
  value = aws_s3_bucket.uploads.arn
}

output "bucket_media_name" {
  value = aws_s3_bucket.media.id
}

output "bucket_media_arn" {
  value = aws_s3_bucket.media.arn
}

output "database_main_address" {
  value = aws_db_instance.main.address
}

output "database_main_port" {
  value = aws_db_instance.main.port
}

output "database_main_secret_arn" {
  value = aws_db_instance.main.master_user_secret[0].secret_arn
}
