provider "aws" {
  region = "eu-west-1"

  default_tags {
    tags = {
      Project     = "base-network"
      Environment = "prod"
      ManagedBy   = "infrapilot"
    }
  }
}
