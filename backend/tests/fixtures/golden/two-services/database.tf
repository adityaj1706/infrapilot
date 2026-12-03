# Database "orders": RDS PostgreSQL in the private subnets.
resource "aws_db_subnet_group" "orders" {
  name       = "two-svc-staging-orders"
  subnet_ids = aws_subnet.private[*].id
}

# No ingress and no egress rules: nothing can reach the database yet.
# Leaving out egress also removes AWS's default allow-all outbound rule.
# Service-to-database access comes with the service template. Add it as
# separate aws_vpc_security_group_ingress_rule / aws_vpc_security_group_egress_rule
# resources, never as inline ingress/egress blocks here: mixing the two styles
# makes Terraform keep rewriting the rules on every apply.
resource "aws_security_group" "orders_db" {
  name        = "infrapilot-two-svc-staging-orders-db"
  description = "Database orders"
  vpc_id      = aws_vpc.main.id
}

resource "aws_db_instance" "orders" {
  identifier     = "two-svc-staging-orders"
  engine         = "postgres"
  engine_version = "16"
  instance_class = "db.t4g.micro"

  allocated_storage = 20
  storage_type      = "gp3"
  storage_encrypted = true

  multi_az                = false
  backup_retention_period = 7
  deletion_protection     = true

  # RDS generates the password and stores it in Secrets Manager, so no
  # password appears in these files or in the Terraform state.
  username                    = "dbadmin"
  manage_master_user_password = true

  db_subnet_group_name   = aws_db_subnet_group.orders.name
  vpc_security_group_ids = [aws_security_group.orders_db.id]
  publicly_accessible    = false

  # To destroy: first apply with deletion_protection = false.
  #
  # Always keep a final snapshot on delete. Snapshot names must be unique per
  # account and region, so the name carries the instance's creation time:
  # timestamp() is evaluated once at create, and ignore_changes keeps that
  # stored value, which is what Terraform uses at delete. The file text stays
  # fixed. AWS never deletes these snapshots; they cost money until removed.
  skip_final_snapshot       = false
  final_snapshot_identifier = "two-svc-staging-orders-final-${formatdate("YYYYMMDDhhmmss", timestamp())}"
  copy_tags_to_snapshot     = true

  lifecycle {
    ignore_changes = [final_snapshot_identifier]
  }
}
