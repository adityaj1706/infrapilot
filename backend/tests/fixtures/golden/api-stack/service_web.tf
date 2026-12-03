# Service "web": an ECS Fargate service behind an Application Load
# Balancer, with target-tracking autoscaling on average CPU. Tasks run in the
# private subnets; only the load balancer can reach them.

resource "aws_cloudwatch_log_group" "web" {
  name              = "/ecs/api-stack-prod-web"
  retention_in_days = 30
}

resource "aws_ecs_cluster" "web" {
  name = "api-stack-prod-web"

  setting {
    name  = "containerInsights"
    value = "enabled"
  }
}

# --- IAM roles -------------------------------------------------------------

data "aws_iam_policy_document" "web_assume" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
  }
}

# Execution role: pull the image and write logs. Nothing application-specific.
resource "aws_iam_role" "web_exec" {
  name               = "api-stack-prod-web-exec"
  assume_role_policy = data.aws_iam_policy_document.web_assume.json
}

resource "aws_iam_role_policy_attachment" "web_exec" {
  role       = aws_iam_role.web_exec.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

# Task role: the application's own identity. Grants attach least-privilege
# policies here; with no grants the task can reach nothing.
resource "aws_iam_role" "web_task" {
  name               = "api-stack-prod-web-task"
  assume_role_policy = data.aws_iam_policy_document.web_assume.json
}

data "aws_iam_policy_document" "web_grant_uploads" {
  statement {
    actions   = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"]
    resources = ["${aws_s3_bucket.uploads.arn}/*"]
  }

  statement {
    actions   = ["s3:ListBucket"]
    resources = [aws_s3_bucket.uploads.arn]
  }
}

resource "aws_iam_role_policy" "web_grant_uploads" {
  name   = "read_write-uploads"
  role   = aws_iam_role.web_task.id
  policy = data.aws_iam_policy_document.web_grant_uploads.json
}

# --- Task definition -------------------------------------------------------

resource "aws_ecs_task_definition" "web" {
  family                   = "api-stack-prod-web"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = "512"
  memory                   = "1024"
  execution_role_arn       = aws_iam_role.web_exec.arn
  task_role_arn            = aws_iam_role.web_task.arn

  container_definitions = jsonencode([
    {
      name      = "web"
      image     = var.web_image
      essential = true

      portMappings = [
        {
          containerPort = 3000
          protocol      = "tcp"
        }
      ]

      logConfiguration = {
        logDriver = "awslogs"
        options = {
          "awslogs-group"         = aws_cloudwatch_log_group.web.name
          "awslogs-region"        = "us-east-1"
          "awslogs-stream-prefix" = "web"
        }
      }
    }
  ])
}

# --- Security groups -------------------------------------------------------

resource "aws_security_group" "web_alb" {
  name        = "infrapilot-ip-api-stack-prod-web-alb"
  description = "Load balancer for service web"
  vpc_id      = aws_vpc.main.id
}

resource "aws_security_group" "web_svc" {
  name        = "infrapilot-ip-api-stack-prod-web-svc"
  description = "Tasks for service web"
  vpc_id      = aws_vpc.main.id
}

resource "aws_vpc_security_group_ingress_rule" "web_alb_http" {
  security_group_id = aws_security_group.web_alb.id
  description       = "HTTP from the internet"
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "tcp"
  from_port         = 80
  to_port           = 80
}

resource "aws_vpc_security_group_ingress_rule" "web_alb_https" {
  count = var.web_certificate_arn == null ? 0 : 1

  security_group_id = aws_security_group.web_alb.id
  description       = "HTTPS from the internet"
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
}

resource "aws_vpc_security_group_egress_rule" "web_alb_to_svc" {
  security_group_id            = aws_security_group.web_alb.id
  description                  = "To the web tasks"
  referenced_security_group_id = aws_security_group.web_svc.id
  ip_protocol                  = "tcp"
  from_port                    = 3000
  to_port                      = 3000
}

resource "aws_vpc_security_group_ingress_rule" "web_svc_from_alb" {
  security_group_id            = aws_security_group.web_svc.id
  description                  = "From the web load balancer"
  referenced_security_group_id = aws_security_group.web_alb.id
  ip_protocol                  = "tcp"
  from_port                    = 3000
  to_port                      = 3000
}

# Outbound HTTPS only: image pulls (registry and S3 layers, through the NAT
# gateway), CloudWatch Logs and other AWS APIs. DNS to the VPC resolver needs
# no rule: security groups do not filter it.
resource "aws_vpc_security_group_egress_rule" "web_svc_https" {
  security_group_id = aws_security_group.web_svc.id
  description       = "HTTPS out: image pulls, logs, AWS APIs"
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
}

# PostgreSQL out, to the main database only.
resource "aws_vpc_security_group_egress_rule" "web_svc_to_main" {
  security_group_id            = aws_security_group.web_svc.id
  description                  = "PostgreSQL to the main database"
  referenced_security_group_id = aws_security_group.main_db.id
  ip_protocol                  = "tcp"
  from_port                    = 5432
  to_port                      = 5432
}

# The main database security group admits only this service.
resource "aws_vpc_security_group_ingress_rule" "web_to_main" {
  security_group_id            = aws_security_group.main_db.id
  description                  = "PostgreSQL from the web service"
  referenced_security_group_id = aws_security_group.web_svc.id
  ip_protocol                  = "tcp"
  from_port                    = 5432
  to_port                      = 5432
}

# --- Load balancer ---------------------------------------------------------

resource "aws_lb" "web" {
  name               = "ip-api-stack-prod-web"
  internal           = false
  load_balancer_type = "application"
  security_groups    = [aws_security_group.web_alb.id]
  subnets            = aws_subnet.public[*].id

  drop_invalid_header_fields = true
}

resource "aws_lb_target_group" "web" {
  name        = "ip-api-stack-prod-web"
  port        = 3000
  protocol    = "HTTP"
  vpc_id      = aws_vpc.main.id
  target_type = "ip"

  health_check {
    path     = "/"
    protocol = "HTTP"
    matcher  = "200-399"
  }
}

# Port 80. Without a certificate it serves the app; with one it only
# redirects to HTTPS, so no request reaches the app unencrypted. One listener
# with a conditional action (not two counted listeners): setting the
# certificate later updates it in place instead of replacing it on port 80.
resource "aws_lb_listener" "web_http" {
  load_balancer_arn = aws_lb.web.arn
  port              = 80
  protocol          = "HTTP"

  dynamic "default_action" {
    for_each = var.web_certificate_arn == null ? [1] : []
    content {
      type             = "forward"
      target_group_arn = aws_lb_target_group.web.arn
    }
  }

  dynamic "default_action" {
    for_each = var.web_certificate_arn == null ? [] : [1]
    content {
      type = "redirect"

      redirect {
        port        = "443"
        protocol    = "HTTPS"
        status_code = "HTTP_301"
      }
    }
  }
}

resource "aws_lb_listener" "web_https" {
  count = var.web_certificate_arn == null ? 0 : 1

  load_balancer_arn = aws_lb.web.arn
  port              = 443
  protocol          = "HTTPS"
  ssl_policy        = "ELBSecurityPolicy-TLS13-1-2-2021-06"
  certificate_arn   = var.web_certificate_arn

  default_action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.web.arn
  }
}

# --- ECS service -----------------------------------------------------------

resource "aws_ecs_service" "web" {
  name            = "web"
  cluster         = aws_ecs_cluster.web.id
  task_definition = aws_ecs_task_definition.web.arn
  desired_count   = 2
  launch_type     = "FARGATE"

  network_configuration {
    subnets          = aws_subnet.private[*].id
    security_groups  = [aws_security_group.web_svc.id]
    assign_public_ip = false
  }

  load_balancer {
    target_group_arn = aws_lb_target_group.web.arn
    container_name   = "web"
    container_port   = 3000
  }

  # The service cannot register targets until a listener forwards to them.
  depends_on = [aws_lb_listener.web_http, aws_lb_listener.web_https]
}

# --- Autoscaling (target tracking on average CPU) --------------------------

resource "aws_appautoscaling_target" "web" {
  service_namespace  = "ecs"
  resource_id        = "service/${aws_ecs_cluster.web.name}/${aws_ecs_service.web.name}"
  scalable_dimension = "ecs:service:DesiredCount"
  min_capacity       = 2
  max_capacity       = 6
}

resource "aws_appautoscaling_policy" "web_cpu" {
  name               = "web-cpu"
  policy_type        = "TargetTrackingScaling"
  service_namespace  = aws_appautoscaling_target.web.service_namespace
  resource_id        = aws_appautoscaling_target.web.resource_id
  scalable_dimension = aws_appautoscaling_target.web.scalable_dimension

  target_tracking_scaling_policy_configuration {
    predefined_metric_specification {
      predefined_metric_type = "ECSServiceAverageCPUUtilization"
    }

    target_value = 55
  }
}
