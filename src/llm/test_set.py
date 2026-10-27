from datetime import datetime

from model.task import Task

tasks = [
    Task(
        id=0,
        name="Work on Developing Application",
        details="Work on building my application.",
        start_time=datetime(2026, 10, 11, 9, 30),
        end_time=datetime(2026, 10, 11, 12, 0),
    ),
    Task(
        id=1,
        name="Study for Biophysics Exam",
        details="Study for the upcoming biophysics exam.",
        start_time=datetime(2026, 10, 11, 13, 0),
        end_time=datetime(2026, 10, 11, 16, 0),
    ),
    Task(
        id=2,
        name="Dinner with friends",
        details="Have dinner with friends.",
        start_time=datetime(2026, 10, 11, 18, 0),
        end_time=datetime(2026, 10, 11, 20, 0),
    ),
    Task(
        id=3,
        name="Last Biophysics Review",
        details="Final review session before the biophysics exam.",
        start_time=datetime(2026, 10, 12, 9, 30),
        end_time=datetime(2026, 10, 12, 11, 0),
    ),
    Task(
        id=4,
        name="Biophysics Exam",
        details="Take the biophysics exam.",
        start_time=datetime(2026, 10, 12, 15, 0),
        end_time=datetime(2026, 10, 12, 16, 30),
    ),
    Task(
        id=5,
        name="Classes",
        details="Attend classes.",
        start_time=datetime(2026, 10, 13, 9, 0),
        end_time=datetime(2026, 10, 13, 11, 45),
    ),
    Task(
        id=6,
        name="Gym and Run",
        details="Go for a run and work out at the gym.",
        start_time=datetime(2026, 10, 13, 16, 0),
        end_time=datetime(2026, 10, 13, 18, 0),
    ),
    Task(
        id=7,
        name="Study Probability",
        details="Study probability for class.",
        start_time=datetime(2026, 10, 13, 19, 0),
        end_time=datetime(2026, 10, 13, 22, 0),
    ),
    Task(
        id=8,
        name="Work on Developing Application",
        details="Work on building my application.",
        start_time=datetime(2026, 10, 14, 13, 30),
        end_time=datetime(2026, 10, 14, 14, 30),
    ),
    Task(
        id=9,
        name="Classes",
        details="Attend classes.",
        start_time=datetime(2026, 10, 14, 15, 0),
        end_time=datetime(2026, 10, 14, 19, 0),
    ),
    Task(
        id=10,
        name="Classes",
        details="Attend classes.",
        start_time=datetime(2026, 10, 15, 9, 0),
        end_time=datetime(2026, 10, 15, 11, 45),
    ),
    Task(
        id=11,
        name="Gym and Run",
        details="Go for a run and work out at the gym.",
        start_time=datetime(2026, 10, 15, 16, 0),
        end_time=datetime(2026, 10, 15, 18, 0),
    ),
    Task(
        id=12,
        name="Developing App",
        details="Work on developing my app.",
        start_time=datetime(2026, 10, 16, 9, 30),
        end_time=datetime(2026, 10, 16, 11, 30),
    ),
    Task(
        id=13,
        name="Lunch with Friends",
        details="Have lunch with friends.",
        start_time=datetime(2026, 10, 16, 12, 0),
        end_time=datetime(2026, 10, 16, 13, 0),
    ),
    Task(
        id=14,
        name="Class",
        details="Attend class.",
        start_time=datetime(2026, 10, 16, 15, 0),
        end_time=datetime(2026, 10, 16, 16, 30),
    ),
    Task(
        id=15,
        name="Neuroscience Review",
        details="Review neuroscience material.",
        start_time=datetime(2026, 10, 17, 12, 30),
        end_time=datetime(2026, 10, 17, 14, 30),
    ),
    Task(
        id=16,
        name="Long Run",
        details="Go on a long run.",
        start_time=datetime(2026, 10, 17, 15, 0),
        end_time=datetime(2026, 10, 17, 18, 0),
    ),
]

tasks_list = [
    task.model_dump(mode='json')
    for task in tasks
]
